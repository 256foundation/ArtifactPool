from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import unittest

from artifactpool.replay import ReplayArtifact, ReplayArtifactError
from artifactpool.stratum import StratumServer


ARTIFACT_PATH = Path(__file__).parents[1] / "artifacts" / "block-845484.json"
GAMMA_ARTIFACT_PATH = (
    Path(__file__).parents[1] / "artifacts" / "block-845123.json"
)
TELEHASH_ARTIFACT_PATH = (
    Path(__file__).parents[1] / "artifacts" / "block-881423.json"
)
EXPECTED_BLOCK_HASH = "00000000000000000000f9d5955aee5c73850dd4ad11dbe56877727724fdf44c"


class ReplayArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = json.loads(ARTIFACT_PATH.read_text(encoding="utf-8"))
        self.artifact = ReplayArtifact.from_dict(self.document)

    def test_loads_and_verifies_artifact(self) -> None:
        self.assertEqual(EXPECTED_BLOCK_HASH, self.artifact.block_hash)
        self.assertEqual(845484, self.artifact.height)
        self.assertEqual("00", self.artifact.winning_extranonce2.hex())
        self.assertEqual(1, self.artifact.extranonce2_size)

    def test_notify_contains_exact_historical_job(self) -> None:
        notify = self.artifact.notify_params()
        self.assertEqual(self.artifact.job_id, notify[0])
        self.assertEqual(
            "ac47fb58dc48dca33b64325126d2b1c8fd67c35f0002968e"
            "0000000000000000",
            notify[1],
        )
        self.assertEqual([], notify[4])
        self.assertEqual("27a3a000", notify[5])
        self.assertEqual("170355f0", notify[6])
        self.assertEqual("66558eda", notify[7])
        self.assertIs(True, notify[8])

    def test_known_submission_rediscoveries_artifact(self) -> None:
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=0,
            version_mask=0,
            share_difficulty=256,
        )
        self.assertTrue(result.accepted)
        self.assertTrue(result.meets_historical_target)
        self.assertTrue(result.artifact_rediscovered)
        self.assertEqual(EXPECTED_BLOCK_HASH, result.hash)
        self.assertEqual(self.artifact.header_raw.hex(), result.header_hex)

    def test_counterfactual_nonce_is_not_artifact(self) -> None:
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=0,
            version_bits=0,
            version_mask=0,
            share_difficulty=256,
        )
        self.assertFalse(result.accepted)
        self.assertFalse(result.artifact_rediscovered)
        self.assertNotEqual(EXPECTED_BLOCK_HASH, result.hash)

    def test_zero_mask_rejects_changed_version_bits(self) -> None:
        with self.assertRaisesRegex(ValueError, "negotiated mask"):
            self.artifact.validate_share(
                extranonce2=self.artifact.winning_extranonce2,
                ntime=self.artifact.ntime,
                nonce=self.artifact.winning_nonce,
                version_bits=0x2000,
                version_mask=0,
                share_difficulty=256,
            )

    def test_one_bit_mask_preserves_base_and_allows_rolled_version(self) -> None:
        base = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=0,
            version_mask=0x4000,
            share_difficulty=256,
        )
        rolled = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=0x4000,
            version_mask=0x4000,
            share_difficulty=256,
        )
        self.assertTrue(base.artifact_rediscovered)
        self.assertFalse(rolled.artifact_rediscovered)

    def test_full_mask_can_reconstruct_historical_version(self) -> None:
        mask = 0x1FFFE000
        notify = self.artifact.notify_params(version_mask=mask)
        self.assertEqual("20000000", notify[5])
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=self.artifact.version & mask,
            version_mask=mask,
            share_difficulty=256,
        )
        self.assertTrue(result.artifact_rediscovered)

    def test_bitaxe_mode_preloads_historical_version(self) -> None:
        mask = 0x1FFFE000
        notify = self.artifact.notify_params(
            version_mask=mask,
            version_bits_mode="bitaxe",
        )
        self.assertEqual("27a3a000", notify[5])
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=0,
            version_mask=mask,
            share_difficulty=256,
            version_bits_mode="bitaxe",
        )
        self.assertTrue(result.artifact_rediscovered)

    def test_bip310_roll_zero_misses_masked_historical_bits(self) -> None:
        mask = 0x1FFFE000
        notify = self.artifact.notify_params(version_mask=mask)
        self.assertEqual("20000000", notify[5])
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=0,
            version_mask=mask,
            share_difficulty=256,
        )
        self.assertFalse(result.artifact_rediscovered)

    def test_bitaxe_mode_reconstructs_when_submit_repeats_masked_job_bits(self) -> None:
        mask = 0x1FFFE000
        result = self.artifact.validate_share(
            extranonce2=self.artifact.winning_extranonce2,
            ntime=self.artifact.ntime,
            nonce=self.artifact.winning_nonce,
            version_bits=self.artifact.version & mask,
            version_mask=mask,
            share_difficulty=256,
            version_bits_mode="bitaxe",
        )
        self.assertTrue(result.artifact_rediscovered)

    def test_tampered_artifact_is_rejected(self) -> None:
        tampered = deepcopy(self.document)
        original = tampered["replay"]["coinbase1"]
        tampered["replay"]["coinbase1"] = original[:-2] + (
            "00" if original[-2:] != "00" else "01"
        )
        with self.assertRaisesRegex(ReplayArtifactError, "Merkle root"):
            ReplayArtifact.from_dict(tampered)

    def test_gamma_hardware_candidate_reconstructs_known_winner(self) -> None:
        artifact = ReplayArtifact.load(GAMMA_ARTIFACT_PATH)
        mask = 0x0000E000
        result = artifact.validate_share(
            extranonce2=artifact.winning_extranonce2,
            ntime=artifact.ntime,
            nonce=artifact.winning_nonce,
            version_bits=artifact.version & mask,
            version_mask=mask,
            share_difficulty=256,
        )
        self.assertEqual(845123, artifact.height)
        self.assertEqual("a57600c8", f"{artifact.winning_nonce:08x}")
        self.assertTrue(result.artifact_rediscovered)

    def test_block_881423_reconstructs_known_winner(self) -> None:
        artifact = ReplayArtifact.load(TELEHASH_ARTIFACT_PATH)
        mask = 0x0000E000
        result = artifact.validate_share(
            extranonce2=artifact.winning_extranonce2,
            ntime=artifact.ntime,
            nonce=artifact.winning_nonce,
            version_bits=artifact.version & mask,
            version_mask=mask,
            share_difficulty=256,
        )
        self.assertEqual(881423, artifact.height)
        self.assertEqual(
            "0000000000000000000269d52c24ea451225613aab095d90d771d4e29aa96cdd",
            result.hash,
        )
        self.assertEqual("ff05fb02", f"{artifact.winning_nonce:08x}")
        self.assertTrue(result.artifact_rediscovered)


class StratumProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.artifact = ReplayArtifact.load(ARTIFACT_PATH)
        self.share_events = []

        async def on_share(_session, submission, result) -> None:
            self.share_events.append((submission, result))

        self.server = StratumServer(
            self.artifact,
            difficulty=256,
            on_share=on_share,
        )
        self.listener = await self.server.start("127.0.0.1", 0)
        socket = self.listener.sockets[0]
        self.port = socket.getsockname()[1]
        self.reader, self.writer = await asyncio.open_connection(
            "127.0.0.1", self.port
        )

    async def asyncTearDown(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()
        self.listener.close()
        await self.listener.wait_closed()
        await asyncio.sleep(0)

    async def send(self, message: dict) -> None:
        self.writer.write(
            (json.dumps(message, separators=(",", ":")) + "\n").encode()
        )
        await self.writer.drain()

    async def receive(self) -> dict:
        line = await asyncio.wait_for(self.reader.readline(), timeout=2)
        self.assertTrue(line)
        return json.loads(line)

    async def connect_bitaxe(self) -> list[dict]:
        # ESP-Miner sends these initial requests without waiting between them.
        await self.send(
            {
                "id": 1,
                "method": "mining.configure",
                "params": [
                    ["version-rolling"],
                    {"version-rolling.mask": "ffffffff"},
                ],
            }
        )
        await self.send(
            {
                "id": 2,
                "method": "mining.subscribe",
                "params": ["bitaxe/BM1370"],
            }
        )
        await self.send(
            {
                "id": 3,
                "method": "mining.authorize",
                "params": ["bitaxe.test", "x"],
            }
        )
        return [await self.receive() for _ in range(5)]

    async def test_bitaxe_handshake_and_known_submit(self) -> None:
        messages = await self.connect_bitaxe()
        configure, subscribe, authorize, difficulty, notify = messages

        self.assertEqual(1, configure["id"])
        self.assertTrue(configure["result"]["version-rolling"])
        self.assertEqual(
            "00000000", configure["result"]["version-rolling.mask"]
        )
        self.assertEqual("00000000", subscribe["result"][1])
        self.assertEqual(1, subscribe["result"][2])
        self.assertTrue(authorize["result"])
        self.assertEqual("mining.set_difficulty", difficulty["method"])
        self.assertEqual([256], difficulty["params"])
        self.assertEqual("mining.notify", notify["method"])
        self.assertEqual(self.artifact.notify_params(), notify["params"])

        await self.send(
            {
                "id": 4,
                "method": "mining.submit",
                "params": [
                    "bitaxe.test",
                    self.artifact.job_id,
                    "00",
                    "66558eda",
                    "d69f5225",
                    "00000000",
                ],
            }
        )
        accepted = await self.receive()
        self.assertTrue(accepted["result"])
        self.assertEqual(1, len(self.share_events))
        self.assertTrue(self.share_events[0][1].artifact_rediscovered)
        self.assertEqual(1, self.server.accepted_shares)
        self.assertEqual(1, self.server.rediscoveries)

        await self.send(
            {
                "id": 5,
                "method": "mining.submit",
                "params": [
                    "bitaxe.test",
                    self.artifact.job_id,
                    "00",
                    "66558eda",
                    "d69f5225",
                    "00000000",
                ],
            }
        )
        duplicate = await self.receive()
        self.assertEqual({"id": 5, "result": True, "error": None}, duplicate)
        self.assertEqual(1, len(self.share_events))
        self.assertEqual(1, self.server.accepted_shares)
        self.assertEqual(1, self.server.rediscoveries)
        self.assertEqual(1, self.server.duplicate_shares)

    async def test_duplicate_low_difficulty_share_remains_rejected(self) -> None:
        await self.connect_bitaxe()
        params = [
            "bitaxe.test", self.artifact.job_id, "00", "66558eda", "d69f5224", "00000000",
        ]
        for request_id in (6, 7):
            await self.send({"id": request_id, "method": "mining.submit", "params": params})
            response = await self.receive()
            self.assertFalse(response["result"])
            self.assertEqual("Low difficulty share", response["reject-reason"])
        self.assertEqual(1, self.server.rejected_shares)
        self.assertEqual(1, self.server.duplicate_shares)

    async def test_version_bits_outside_mask_count_as_rejected(self) -> None:
        await self.connect_bitaxe()
        params = [
            "bitaxe.test",
            self.artifact.job_id,
            "00",
            "66558eda",
            "d69f5225",
            "00002000",
        ]
        await self.send({"id": 9, "method": "mining.submit", "params": params})
        response = await self.receive()
        self.assertFalse(response["result"])
        self.assertRegex(response["reject-reason"], "negotiated mask")
        self.assertEqual(1, self.server.rejected_shares)
        self.assertEqual(0, self.server.duplicate_shares)
        self.assertEqual(0, len(self.share_events))

        await self.send({"id": 10, "method": "mining.submit", "params": params})
        duplicate = await self.receive()
        self.assertFalse(duplicate["result"])
        self.assertEqual(1, self.server.rejected_shares)
        self.assertEqual(1, self.server.duplicate_shares)

    async def test_unknown_method_returns_jsonrpc_error(self) -> None:
        await self.send({"id": 8, "method": "unknown.method", "params": []})
        response = await self.receive()
        self.assertEqual(8, response["id"])
        self.assertEqual(-32601, response["error"][0])


class StratumConfigurationTests(unittest.TestCase):
    def test_configurable_version_mask_is_advertised(self) -> None:
        artifact = ReplayArtifact.load(ARTIFACT_PATH)
        server = StratumServer(artifact, version_mask=0x4000)
        self.assertEqual(0x4000, server.version_mask)

    def test_full_version_mask_is_supported(self) -> None:
        artifact = ReplayArtifact.load(ARTIFACT_PATH)
        server = StratumServer(artifact, version_mask=0x1FFFE000)
        self.assertEqual(0x1FFFE000, server.version_mask)

    def test_bitaxe_version_bits_mode_is_supported(self) -> None:
        artifact = ReplayArtifact.load(ARTIFACT_PATH)
        server = StratumServer(
            artifact,
            version_mask=0x1FFFE000,
            version_bits_mode="bitaxe",
        )
        self.assertEqual("bitaxe", server.version_bits_mode)

    def test_version_mask_is_limited_to_bip320(self) -> None:
        artifact = ReplayArtifact.load(ARTIFACT_PATH)
        with self.assertRaisesRegex(ValueError, "outside the BIP320"):
            StratumServer(artifact, version_mask=0x80000000)

    def test_rejects_difficulty_above_known_winning_hash(self) -> None:
        artifact = ReplayArtifact.load(ARTIFACT_PATH)
        impossible_difficulty = int(
            artifact.validate_share(
                extranonce2=artifact.winning_extranonce2,
                ntime=artifact.ntime,
                nonce=artifact.winning_nonce,
                version_bits=0,
                version_mask=0,
                share_difficulty=256,
            ).difficulty.split(".", 1)[0]
        ) + 1
        with self.assertRaisesRegex(ValueError, "higher than"):
            StratumServer(artifact, difficulty=impossible_difficulty)


if __name__ == "__main__":
    unittest.main()
