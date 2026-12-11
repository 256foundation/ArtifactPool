from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from artifactpool.dashboard import DashboardServer, DashboardState
from artifactpool.electrum import MAINNET_GENESIS_HASH
from artifactpool.operator import Operator
from artifactpool.replay import ReplayArtifact
from artifactpool.stratum import StratumServer
from artifactpool.tracking import ArtifactTracker


ROOT = Path(__file__).parents[1]
CORE_ARTIFACT = ReplayArtifact.load(ROOT / "artifacts/block-845484.json")
STARTUP_ARTIFACT = ReplayArtifact.load(ROOT / "artifacts/block-845123.json")


class OperatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name)
        self.tracker = ArtifactTracker(path / "stats.sqlite3")
        self.addCleanup(self.tracker.close)
        self.server = StratumServer(STARTUP_ARTIFACT, tracker=self.tracker)
        self.stratum = await self.server.start("127.0.0.1", 0)
        self.addAsyncCleanup(self.server.stop)
        self.operator = Operator(path / "operator.json")
        self.operator.bind(
            self.server, [STARTUP_ARTIFACT], rotation_seconds=10,
            advance_on_rediscovery=False, fallback_rotation=0,
            fallback_version_mask=0, fallback_version_bits_mode="bip310",
        )
        dashboard = DashboardServer(
            DashboardState(self.server, [STARTUP_ARTIFACT], self.tracker), self.operator
        )
        self.http = await dashboard.start("127.0.0.1", 0)
        self.addAsyncCleanup(dashboard.stop)
        self.rpc_methods = []
        self.release_tip = asyncio.Event()
        self.release_tip.set()
        rpc = await asyncio.start_server(self.fake_core, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close_listener, rpc)
        self.rpc_url = f"http://127.0.0.1:{self.port(rpc)}"
        artifact_path = ROOT / "artifacts/block-845484.json"
        self.core_json = json.loads(artifact_path.read_text())
        self.raw_block = (ROOT / "tests/fixtures/block_845484.hex").read_text().strip()

    @staticmethod
    def port(server: asyncio.AbstractServer) -> int:
        return server.sockets[0].getsockname()[1]

    @staticmethod
    async def close_listener(listener: asyncio.AbstractServer) -> None:
        listener.close()
        await listener.wait_closed()

    async def fake_core(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode()
            headers = dict(line.lower().split(": ", 1) for line in request.splitlines()[1:-1])
            data = json.loads(await reader.readexactly(int(headers["content-length"])))
            self.rpc_methods.append(data["method"])
            if data["method"] == "getblockchaininfo":
                await self.release_tip.wait()
            result = {
                "getblockchaininfo": {"chain": "main", "blocks": CORE_ARTIFACT.height},
                "getblockhash": CORE_ARTIFACT.block_hash,
                "getblockheader": CORE_ARTIFACT.header_raw.hex(),
                "getblock": self.raw_block,
            }[data["method"]]
            body = json.dumps({"result": result, "error": None, "id": data["id"]}).encode()
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def fake_electrum(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        artifact = self.core_json
        branch = [bytes.fromhex(item)[::-1].hex() for item in artifact["coinbase_merkle_branch"]]
        results = {
            "server.version": ["test-electrum", "1.4"],
            "server.features": {"genesis_hash": MAINNET_GENESIS_HASH},
            "blockchain.headers.subscribe": {"height": CORE_ARTIFACT.height, "hex": CORE_ARTIFACT.header_raw.hex()},
            "blockchain.block.headers": {"count": 1, "hex": CORE_ARTIFACT.header_raw.hex()},
            "blockchain.transaction.id_from_pos": {"tx_hash": artifact["coinbase"]["txid"], "merkle": branch},
            "blockchain.transaction.get": artifact["coinbase"]["full_hex"],
        }
        try:
            while line := await reader.readline():
                data = json.loads(line)
                body = {"id": data["id"], "result": results[data["method"]]}
                writer.write((json.dumps(body) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def request(
        self, path: str, data: dict | None = None, *,
        host: str | None = None, origin: str | None = None,
    ) -> tuple[int, dict]:
        port = self.port(self.http)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        host = host or f"127.0.0.1:{port}"
        method = "GET" if data is None else "POST"
        headers = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
        body = json.dumps(data).encode() if data is not None else b""
        if body:
            headers += f"Origin: {origin or 'http://' + host}\r\n"
            headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        writer.write(headers.encode() + b"\r\n" + body)
        try:
            response = await asyncio.wait_for(reader.read(), 3)
        finally:
            writer.close()
            await writer.wait_closed()
        head, result = response.split(b"\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(result)

    async def wait_until_idle(self) -> dict:
        for _ in range(80):
            status, data = await self.request("/api/operator")
            self.assertEqual(200, status)
            if not data["busy"]:
                return data
            await asyncio.sleep(0.025)
        self.fail("operator did not finish")

    async def miner(self, worker: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port(self.stratum))
        self.addAsyncCleanup(self.close_miner, writer)
        for method, params in (
            ("mining.configure", [["version-rolling"], {}]),
            ("mining.subscribe", ["Bitaxe/Test"]),
            ("mining.authorize", [worker, "x"]),
        ):
            writer.write((json.dumps({"id": 1, "method": method, "params": params}) + "\n").encode())
        for _ in range(5):
            notice = json.loads(await asyncio.wait_for(reader.readline(), 2))
        self.assertEqual("mining.notify", notice["method"])
        return reader, writer, notice["params"][0]

    @staticmethod
    async def close_miner(writer: asyncio.StreamWriter) -> None:
        writer.close()
        await writer.wait_closed()

    async def submit(
        self, miner: tuple[asyncio.StreamReader, asyncio.StreamWriter, str], worker: str,
        job_id: str | list | None = None,
    ) -> dict:
        reader, writer, known_job = miner
        request = {
            "id": 2, "method": "mining.submit", "params": [
                worker, known_job if job_id is None else job_id, "00",
                f"{CORE_ARTIFACT.ntime:08x}", f"{CORE_ARTIFACT.winning_nonce:08x}",
                f"{CORE_ARTIFACT.version & self.server.version_mask:08x}",
            ],
        }
        writer.write((json.dumps(request) + "\n").encode())
        return json.loads(await asyncio.wait_for(reader.readline(), 2))

    async def test_core_search_activate_discover_restore(self) -> None:
        original = await self.miner("gamma")
        initial = (await self.request("/api/status"))[1]
        self.assertEqual("Bitaxe/Test", initial["runtime"]["sessions"][0]["user_agent"])
        node = {"kind": "core", "endpoint": self.rpc_url}
        self.assertEqual(200, (await self.request("/api/operator/node", node))[0])
        self.assertEqual(200, (await self.request("/api/operator/check", node))[0])
        self.assertEqual("connected", (await self.wait_until_idle())["probe"]["status"])
        search = {"start_height": CORE_ARTIFACT.height, "nonce_byte_max": 255, "max_artifacts": 1}
        self.assertEqual(200, (await self.request("/api/operator/search", search))[0])
        result = await self.wait_until_idle()
        self.assertEqual("complete", result["scan"]["status"], result["scan"])
        self.assertEqual(STARTUP_ARTIFACT, self.server.artifact)
        self.assertEqual(1, len(self.server.runtime_status()["sessions"]))
        catalog_id = result["latest_build"]["id"]
        self.assertEqual(200, (await self.request("/api/operator/activate", {"id": catalog_id}))[0])
        self.assertEqual(b"", await asyncio.wait_for(original[0].read(), 2))
        self.assertEqual([CORE_ARTIFACT], Operator(self.operator.path).active_artifacts())

        first = await self.miner("gamma")
        second = await self.miner("gamma")
        self.assertEqual(-32602, (await self.submit(first, "other"))["error"][0])
        self.assertEqual(-32602, (await self.submit(first, "gamma", ["invalid"]))["error"][0])
        self.assertTrue((await self.submit(first, "gamma"))["result"])
        self.assertTrue((await self.submit(first, "gamma"))["result"])
        self.assertTrue((await self.submit(second, "gamma"))["result"])
        snapshot = (await self.request("/api/status"))[1]
        self.assertEqual(1, snapshot["discoveries"]["artifacts_found"])
        self.assertEqual(2, snapshot["discoveries"]["rediscovery_submissions"])
        self.assertEqual(1, snapshot["runtime"]["duplicate_shares"])
        self.assertEqual(2, snapshot["runtime"]["accepted_shares"])
        counters = self.tracker.summary()["workers"][0]
        self.assertEqual(1, counters["duplicate_shares"])
        self.assertEqual(2, counters["accepted_shares"])
        found = snapshot["artifacts"][0]["outcomes"]["gamma"]
        self.assertEqual("found", found["status"])
        self.assertEqual("none", found["previous_status"])
        self.assertEqual(2, found["current_find_count"])

        self.assertEqual(200, (await self.request("/api/operator/activate", {"id": None}))[0])
        snapshot = (await self.request("/api/status"))[1]
        self.assertEqual(STARTUP_ARTIFACT.block_hash, snapshot["artifacts"][0]["hash"])
        self.assertEqual(1, snapshot["discoveries"]["artifacts_found"])
        await self.miner("gamma")
        self.assertEqual(3, self.tracker.summary()["workers"][0]["jobs_served"])
        self.assertEqual({"getblockchaininfo", "getblockhash", "getblockheader", "getblock"}, set(self.rpc_methods))

    async def test_electrum_search_and_cancelled_search_preserve_previous_catalog(self) -> None:
        electrum = await asyncio.start_server(self.fake_electrum, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close_listener, electrum)
        node = {"kind": "electrum", "endpoint": f"127.0.0.1:{self.port(electrum)}"}
        search = {"start_height": CORE_ARTIFACT.height, "end_height": CORE_ARTIFACT.height, "nonce_byte_max": 255}
        self.assertEqual(200, (await self.request("/api/operator/node", node))[0])
        self.assertEqual(200, (await self.request("/api/operator/search", search))[0])
        result = await self.wait_until_idle()
        self.assertEqual("complete", result["scan"]["status"], result["scan"])
        self.assertEqual(
            200, (await self.request("/api/operator/search", {**search, "nonce_byte_max": 4}))[0]
        )
        no_matches = await self.wait_until_idle()
        self.assertEqual("failed", no_matches["scan"]["status"])
        self.assertEqual(1, no_matches["scan"]["scanned_headers"])
        self.assertEqual(result["latest_build"], no_matches["latest_build"])

        self.assertEqual(200, (await self.request("/api/operator/node", {"kind": "core", "endpoint": self.rpc_url}))[0])
        self.release_tip.clear()
        try:
            self.assertEqual(200, (await self.request("/api/operator/search", search))[0])
            self.assertEqual("running", (await self.request("/api/operator"))[1]["scan"]["status"])
            self.assertEqual(400, (await self.request("/api/operator/search", search))[0])
            self.assertEqual(200, (await self.request("/api/operator/cancel", {}))[0])
        finally:
            self.release_tip.set()
        cancelled = await self.wait_until_idle()
        self.assertEqual("cancelled", cancelled["scan"]["status"])
        self.assertEqual(result["latest_build"], cancelled["latest_build"])

    async def test_empty_pool_waits_for_catalog_and_can_be_cleared(self) -> None:
        await self.server.replace_catalog(
            [], rotation_seconds=0, advance_on_rediscovery=False,
            version_mask=0, version_bits_mode="bip310", persist=lambda: None,
        )
        self.operator.fallback = []
        blank = (await self.request("/api/status"))[1]
        self.assertEqual("empty", blank["runtime"]["catalog_mode"])
        self.assertIsNone(blank["runtime"]["job_id"])
        self.assertIsNone(blank["current_block"])
        self.assertEqual([], blank["artifacts"])
        self.assertTrue((await self.request("/api/operator"))[1]["startup_empty"])

        reader, writer = await asyncio.open_connection("127.0.0.1", self.port(self.stratum))
        self.addAsyncCleanup(self.close_miner, writer)
        writer.write(b'{"id":1,"method":"mining.subscribe","params":[]}\n')
        reply = json.loads(await asyncio.wait_for(reader.readline(), 2))
        self.assertEqual("Pool is waiting for a replay catalog", reply["error"][1])

        node = {"kind": "core", "endpoint": self.rpc_url}
        search = {"start_height": CORE_ARTIFACT.height, "nonce_byte_max": 255}
        self.assertEqual(200, (await self.request("/api/operator/node", node))[0])
        self.assertEqual(200, (await self.request("/api/operator/search", search))[0])
        built = await self.wait_until_idle()
        catalog_id = built["latest_build"]["id"]
        self.assertEqual(200, (await self.request("/api/operator/activate", {"id": catalog_id}))[0])
        self.assertEqual(b"", await asyncio.wait_for(reader.read(), 2))
        self.assertEqual(CORE_ARTIFACT, self.server.artifact)
        self.assertEqual(200, (await self.request("/api/operator/activate", {"id": None}))[0])
        self.assertEqual([], (await self.request("/api/status"))[1]["artifacts"])

    async def test_operator_requires_local_host_and_same_origin(self) -> None:
        address = {"kind": "core", "endpoint": self.rpc_url}
        cross_origin, _ = await self.request("/api/operator/node", address, origin="http://other.test")
        self.assertEqual(403, cross_origin)
        rebound, _ = await self.request("/api/operator", host="other.test")
        self.assertEqual(403, rebound)
        credentials, _ = await self.request(
            "/api/operator/node", {"kind": "core", "endpoint": "http://user:password@127.0.0.1:8332"}
        )
        self.assertEqual(400, credentials)
        self.assertFalse(self.operator.path.exists())
