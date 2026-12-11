from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from artifactpool.dashboard import (
    DashboardServer,
    DashboardState,
    artifact_block_details,
    miner_endpoint,
)
from artifactpool.replay import ReplayArtifact
from artifactpool.tracking import ArtifactTracker


ROOT = Path(__file__).parents[1]
ARTIFACTS = [
    ReplayArtifact.load(ROOT / "artifacts" / "block-845484.json"),
    ReplayArtifact.load(ROOT / "artifacts" / "block-845123.json"),
]


class FakeStratumServer:
    def runtime_status(self) -> dict:
        return {
            "catalog_index": 1,
            "catalog_total": 2,
            "catalog_mode": "loop",
            "run_id": "current-run",
            "pass": 1,
            "job_id": "job-2",
            "job_served_at": "2026-01-01T00:00:00+00:00",
            "job_elapsed_seconds": 2.0,
            "rotation_seconds": 10.0,
            "difficulty": 256,
            "accepted_shares": 0,
            "rejected_shares": 0,
            "rediscoveries": 0,
            "sessions": [
                {
                    "session_id": 1,
                    "worker": "miner.test",
                    "peer": "('127.0.0.1', 12345)",
                    "connected_at": "2026-01-01T00:00:00+00:00",
                    "subscribed": True,
                    "authorized": True,
                    "job_id": "job-2",
                }
            ],
        }


class MinerEndpointTests(unittest.TestCase):
    def test_uses_lan_address_and_actual_stratum_port_for_wildcard(self) -> None:
        listener = Mock(sockets=[
            Mock(family=socket.AF_INET, **{"getsockname.return_value": ("0.0.0.0", 13333)}),
        ])
        with patch("artifactpool.dashboard._interface_address", return_value="192.168.1.204"):
            self.assertEqual(
                {"host": "192.168.1.204", "port": 13333,
                 "url": "stratum+tcp://192.168.1.204:13333", "local_only": False},
                miner_endpoint(listener),
            )
        self.assertEqual(
            "stratum+tcp://pool.local:13333", miner_endpoint(listener, "pool.local")["url"]
        )

    def test_formats_ipv6_and_identifies_loopback(self) -> None:
        listener = Mock(sockets=[
            Mock(family=socket.AF_INET6, **{"getsockname.return_value": ("::1", 3333, 0, 0)}),
        ])
        endpoint = miner_endpoint(listener)
        self.assertEqual("stratum+tcp://[::1]:3333", endpoint["url"])
        self.assertTrue(endpoint["local_only"])


class DashboardStateTests(unittest.TestCase):
    def test_parses_coinbase_message_and_block_details(self) -> None:
        details = artifact_block_details(ARTIFACTS[1])
        self.assertEqual("/Foundry USA Pool #dropgold/", details["coinbase_message"])
        self.assertEqual(49, details["script_sig_size"])
        self.assertEqual("170355f0", details["nbits"])
        self.assertEqual(12, details["merkle_branch_depth"])
        self.assertTrue(details["network_difficulty"].startswith("84381461788831"))

    def test_catalog_outcomes_and_connected_worker_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tracker = ArtifactTracker(Path(temporary) / "stats.sqlite3")
            tracker.record_attempt(
                worker="miner.test",
                job_id="job-1",
                block_hash=ARTIFACTS[0].block_hash,
                height=ARTIFACTS[0].height,
            )
            tracker.record_attempt(
                worker="miner.test",
                job_id="job-2",
                block_hash=ARTIFACTS[1].block_hash,
                height=ARTIFACTS[1].height,
                run_id="current-run",
                catalog_pass=1,
            )
            state = DashboardState(FakeStratumServer(), ARTIFACTS, tracker)
            snapshot = state.snapshot()
            first = snapshot["artifacts"][0]["outcomes"]["miner.test"]
            self.assertEqual("pending", first["status"])
            self.assertEqual("not_found", first["previous_status"])
            self.assertEqual("current", snapshot["artifacts"][1]["outcomes"]["miner.test"]["status"])
            self.assertEqual(1, snapshot["workers"][0]["tested"])
            self.assertEqual(1, snapshot["workers"][0]["previous_tested"])
            self.assertTrue(snapshot["workers"][0]["connected"])

            tracker.record_discovery(
                worker="miner.test",
                block_hash=ARTIFACTS[0].block_hash,
                height=ARTIFACTS[0].height,
                nonce=ARTIFACTS[0].winning_nonce,
                extranonce2="00",
            )
            found = state.snapshot()["artifacts"][0]["outcomes"]["miner.test"]
            self.assertEqual("pending", found["status"])
            self.assertEqual("found", found["previous_status"])
            self.assertEqual(f"{ARTIFACTS[0].winning_nonce:08x}", found["nonce"])
            tracker.record_discovery(
                worker="miner.test",
                block_hash=ARTIFACTS[1].block_hash,
                height=ARTIFACTS[1].height,
                nonce=ARTIFACTS[1].winning_nonce,
                extranonce2="00",
                job_id="job-2",
                run_id="current-run",
                catalog_pass=1,
            )
            current = state.snapshot()["artifacts"][1]["outcomes"]["miner.test"]
            self.assertEqual("found", current["status"])
            tracker.close()


class DashboardHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        class StaticState:
            def snapshot(self) -> dict:
                return {"ok": True, "artifacts": []}

        self.server = DashboardServer(StaticState())  # type: ignore[arg-type]
        self.listener = await self.server.start("127.0.0.1", 0)
        self.port = self.listener.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        await self.server.stop()

    async def request(self, target: str, method: str = "GET") -> tuple[str, bytes]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"{method} {target} HTTP/1.1\r\nHost: test\r\n\r\n".encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), 2)
        writer.close()
        await writer.wait_closed()
        head, body = response.split(b"\r\n\r\n", 1)
        return head.decode(), body

    async def test_serves_dashboard_and_live_json(self) -> None:
        head, body = await self.request("/")
        self.assertIn("200 OK", head)
        self.assertIn(b"artifactPool", body)
        api_head, api_body = await self.request("/api/status")
        self.assertIn("application/json", api_head)
        self.assertTrue(json.loads(api_body)["ok"])

    async def test_rejects_unknown_route_and_method(self) -> None:
        missing, _ = await self.request("/missing")
        self.assertIn("404 Not Found", missing)
        method, _ = await self.request("/", "POST")
        self.assertIn("405 Method Not Allowed", method)
