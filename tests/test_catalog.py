from __future__ import annotations

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from artifactpool.bitcoin import parse_header
from artifactpool.catalog import (
    CATALOG_SCHEMA, CATALOG_VERSION, build_catalog_from_source, load_catalog,
)
from artifactpool.catalog_cli import main as catalog_cli_main
from artifactpool.replay import ReplayArtifact
from artifactpool.stratum import StratumServer
from artifactpool.tracking import ArtifactTracker


ROOT = Path(__file__).parents[1]
ARTIFACT_845123 = ROOT / "artifacts" / "block-845123.json"
ARTIFACT_845484 = ROOT / "artifacts" / "block-845484.json"


class CatalogAndTrackingTests(unittest.TestCase):
    def test_load_catalog_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            index = root / "catalog.json"
            index.write_text(
                json.dumps(
                    {
                        "schema": CATALOG_SCHEMA,
                        "schema_version": CATALOG_VERSION,
                        "artifacts": [
                            {
                                "path": str(ARTIFACT_845123),
                                "height": 845123,
                                "hash": "00000000000000000000b2d10360c7313de304a6c71dc78bfcbc7fb66ea37771",
                                "ntime": 1716663999,
                                "nonce": "a57600c8",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            catalog = load_catalog(index)
            artifacts = catalog.load_artifacts()
            self.assertEqual(1, len(artifacts))
            self.assertEqual(845123, artifacts[0].height)

    def test_artifact_limit_counts_successful_compatible_imports(self) -> None:
        rejected = json.loads(ARTIFACT_845123.read_text())
        accepted = json.loads(ARTIFACT_845484.read_text())
        first_height = accepted["block"]["height"] - 1
        rejected["block"]["height"] = first_height
        # Move one byte across the split while keeping the exact historical coinbase.
        replay = rejected["replay"]
        replay["extranonce1"] += replay["winning_extranonce2"]
        replay["winning_extranonce2"] = replay["coinbase2"][:2]
        replay["coinbase2"] = replay["coinbase2"][2:]
        first = parse_header(bytes.fromhex(rejected["block"]["header"]["raw_hex"]))
        second = parse_header(bytes.fromhex(accepted["block"]["header"]["raw_hex"]))

        class Source:
            def headers(self, start_height, end_height):
                yield first_height, first
                # Simulate the scan's adjacent-header link between the fixed fixtures.
                yield first_height + 1, replace(second, previous_hash_internal=first.hash_internal)
                raise AssertionError("search continued past the artifact limit")

            def artifact(self, height, header):
                return rejected if height == first_height else accepted

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            path = build_catalog_from_source(
                Source(), output_dir=output, start_height=first_height,
                end_height=first_height + 2, nonce_byte_max=255, max_artifacts=1,
            )
            catalog = load_catalog(path)
            self.assertEqual(2, catalog.metadata["scanned_headers"])
            self.assertEqual(2, catalog.metadata["header_candidates"])
            self.assertEqual([ReplayArtifact.load(ARTIFACT_845484)], catalog.load_artifacts())
            self.assertEqual(1, len(list((output / "artifacts").iterdir())))

    def test_tracker_counts_unique_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tracker = ArtifactTracker(Path(temporary) / "stats.sqlite3")
            tracker.record_attempt(
                worker="gamma.test",
                job_id="job-1",
                block_hash="hash-1",
                height=1,
            )
            tracker.record_attempt(
                worker="gamma.test",
                job_id="job-2",
                block_hash="hash-1",
                height=1,
            )
            tracker.record_share(worker="gamma.test", accepted=True)
            tracker.record_discovery(
                worker="gamma.test",
                block_hash="hash-1",
                height=1,
                nonce=2,
                extranonce2="00",
            )
            tracker.record_discovery(
                worker="gamma.test",
                block_hash="hash-1",
                height=1,
                nonce=2,
                extranonce2="00",
            )
            worker = tracker.summary()["workers"][0]
            tracker.close()
            self.assertEqual(2, worker["jobs_served"])
            self.assertEqual(1, worker["artifacts_tested"])
            self.assertEqual(1, worker["artifacts_found"])
            self.assertEqual(2, worker["rediscovery_submissions"])


class CatalogRotationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.first = ReplayArtifact.load(ARTIFACT_845484)
        self.second = ReplayArtifact.load(ARTIFACT_845123)
        self.server = StratumServer(
            [self.first, self.second],
            difficulty=256,
            version_mask=0xE000,
            loop_catalog=False,
        )
        self.listener = await self.server.start("127.0.0.1", 0)
        self.port = self.listener.sockets[0].getsockname()[1]
        self.reader, self.writer = await asyncio.open_connection(
            "127.0.0.1", self.port
        )

    async def asyncTearDown(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()
        self.listener.close()
        await self.listener.wait_closed()
        await self.server.stop()

    async def send(self, message: dict) -> None:
        self.writer.write((json.dumps(message) + "\n").encode())
        await self.writer.drain()

    async def receive(self) -> dict:
        return json.loads(await asyncio.wait_for(self.reader.readline(), 2))

    async def test_rotates_clean_jobs_and_validates_by_job_id(self) -> None:
        await self.send(
            {
                "id": 1,
                "method": "mining.configure",
                "params": [["version-rolling"], {}],
            }
        )
        await self.send(
            {"id": 2, "method": "mining.subscribe", "params": ["test"]}
        )
        await self.send(
            {"id": 3, "method": "mining.authorize", "params": ["gamma.test", "x"]}
        )
        initial = [await self.receive() for _ in range(5)]
        first_job_id = initial[-1]["params"][0]
        self.assertLessEqual(len(first_job_id.encode("ascii")), 31)
        await self.server.rotate()
        rotated = await self.receive()
        second_job_id = rotated["params"][0]
        self.assertNotEqual(first_job_id, second_job_id)
        self.assertLessEqual(len(second_job_id.encode("ascii")), 31)
        self.assertEqual(
            self.second.notify_params(version_mask=0xE000, job_id=second_job_id),
            rotated["params"],
        )

        await self.send(
            {
                "id": 4,
                "method": "mining.submit",
                "params": [
                    "gamma.test",
                    second_job_id,
                    "00",
                    f"{self.second.ntime:08x}",
                    f"{self.second.winning_nonce:08x}",
                    f"{self.second.version & 0xE000:08x}",
                ],
            }
        )
        accepted = await self.receive()
        self.assertTrue(accepted["result"])
        self.assertEqual(1, self.server.rediscoveries)

        await self.server.rotate()
        await asyncio.wait_for(self.server.wait_catalog_complete(), 1)
        self.assertEqual(second_job_id, self.server.current_job.job_id)

    async def test_loop_mode_wraps_to_first_artifact(self) -> None:
        server = StratumServer(
            [self.first, self.second],
            difficulty=256,
            version_mask=0xE000,
            loop_catalog=True,
        )
        listener = await server.start("127.0.0.1", 0)
        try:
            server.mark_job_served(server.current_job)
            await server.rotate()
            self.assertEqual(self.second.height, server.artifact.height)
            server.mark_job_served(server.current_job)
            await server.rotate()
            self.assertEqual(self.first.height, server.artifact.height)
        finally:
            listener.close()
            await listener.wait_closed()
            await server.stop()

    async def test_timer_waits_until_a_job_is_sent(self) -> None:
        server = StratumServer(
            [self.first, self.second],
            difficulty=256,
            version_mask=0xE000,
            rotation_seconds=0.01,
            loop_catalog=False,
        )
        listener = await server.start("127.0.0.1", 0)
        try:
            await asyncio.sleep(0.05)
            self.assertEqual(self.first.height, server.artifact.height)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(server.wait_catalog_complete(), 0.02)
        finally:
            listener.close()
            await listener.wait_closed()
            await server.stop()

    async def test_immediate_advance_resets_next_job_deadline(self) -> None:
        server = StratumServer(
            [self.first, self.second],
            difficulty=256,
            version_mask=0xE000,
            rotation_seconds=0.1,
            loop_catalog=False,
        )
        listener = await server.start("127.0.0.1", 0)
        try:
            server.mark_job_served(server.current_job)
            await asyncio.sleep(0.06)
            await server.rotate()
            server.mark_job_served(server.current_job)
            await asyncio.sleep(0.06)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(server.wait_catalog_complete(), 0.005)
            await asyncio.wait_for(server.wait_catalog_complete(), 0.06)
        finally:
            listener.close()
            await listener.wait_closed()
            await server.stop()


class CatalogCliTests(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> tuple[int, MagicMock]:
        client = MagicMock()
        client.__enter__.return_value = client
        source = MagicMock()
        source.tip.return_value = {"height": 845123, "timestamp": 1716663999}
        stdout = StringIO()
        stderr = StringIO()
        with patch(
            "artifactpool.catalog_cli.ElectrumClient", return_value=client
        ) as constructor, patch(
            "artifactpool.catalog_cli.ElectrumCatalogSource", return_value=source
        ), patch(
            "artifactpool.catalog_cli.build_catalog_from_source",
            return_value=Path("out/catalog.json"),
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            status = catalog_cli_main(argv)
        return status, constructor

    def test_electrum_tls_defaults_off(self) -> None:
        status, constructor = self._run_main(
            [
                "--electrum-server",
                "electrum.example:50001",
                "--output-dir",
                "out",
                "--start-height",
                "845123",
            ]
        )
        self.assertEqual(0, status)
        constructor.assert_called_once_with(
            "electrum.example:50001",
            use_ssl=False,
            timeout=30.0,
        )

    def test_electrum_tls_flag_enables_ssl(self) -> None:
        status, constructor = self._run_main(
            [
                "--electrum-server",
                "electrum.example:50002",
                "--output-dir",
                "out",
                "--start-height",
                "845123",
                "--electrum-tls",
            ]
        )
        self.assertEqual(0, status)
        constructor.assert_called_once_with(
            "electrum.example:50002",
            use_ssl=True,
            timeout=30.0,
        )


if __name__ == "__main__":
    unittest.main()
