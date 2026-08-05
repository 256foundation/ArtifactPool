from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from artifactpool.bitcoin import (
    BitcoinFormatError,
    display_hash,
    fold_merkle_branch,
    merkle_branch,
    merkle_root,
    parse_block,
    sha256d,
    target_from_compact,
)
from artifactpool.electrum import ElectrumClient, ElectrumError, parse_server_address
from artifactpool.importer import (
    ArtifactImportError,
    import_electrum_data,
    import_raw_block,
)


FIXTURE = Path(__file__).parent / "fixtures" / "block_100000.hex"
SEGWIT_FIXTURE = Path(__file__).parent / "fixtures" / "block_845484.hex"
EXPECTED_BLOCK_HASH = "000000000003ba27aa200b1cecaad478d2b00432346c3f1f3986da1afd33e506"
EXPECTED_PREVIOUS_HASH = "000000000002d01c1fccc21636b607dfd930d31d01c3a62104612a1719011250"
EXPECTED_MERKLE_ROOT = "f3e94742aca4b5ef85488dc37c06c3282295ffec960994b2c0d5ac2a25a95766"
EXPECTED_COINBASE_TXID = "8c14f0db3df150123e6f3dbbf30f8b955a8249b62ac1d1ff16284aefa3d06d87"
EXPECTED_SEGWIT_BLOCK_HASH = "00000000000000000000f9d5955aee5c73850dd4ad11dbe56877727724fdf44c"
EXPECTED_SEGWIT_MERKLE_ROOT = "a97d29258fb53ee286d288d0df04fe83240db16cf41597f13530743f0d38d040"


def fixture_bytes() -> bytes:
    return bytes.fromhex(FIXTURE.read_text(encoding="ascii"))


def segwit_fixture_bytes() -> bytes:
    return bytes.fromhex(SEGWIT_FIXTURE.read_text(encoding="ascii"))


class BlockPrimitiveTests(unittest.TestCase):
    def test_parse_known_block(self) -> None:
        block = parse_block(fixture_bytes())
        self.assertEqual(EXPECTED_BLOCK_HASH, block.header.block_hash)
        self.assertEqual(EXPECTED_PREVIOUS_HASH, block.header.previous_hash)
        self.assertEqual(EXPECTED_MERKLE_ROOT, block.header.merkle_root)
        self.assertEqual(4, len(block.transactions))
        self.assertEqual(EXPECTED_COINBASE_TXID, block.transactions[0].txid)
        self.assertTrue(block.transactions[0].is_coinbase)
        self.assertFalse(block.transactions[0].has_witness)

    def test_merkle_root_and_coinbase_branch(self) -> None:
        block = parse_block(fixture_bytes())
        hashes = [transaction.txid_internal for transaction in block.transactions]
        root = merkle_root(hashes)
        branch = merkle_branch(hashes, 0)
        self.assertEqual(EXPECTED_MERKLE_ROOT, display_hash(root))
        self.assertEqual(root, fold_merkle_branch(hashes[0], branch))
        self.assertEqual(2, len(branch))

    def test_parse_and_strip_segwit_coinbase(self) -> None:
        block = parse_block(segwit_fixture_bytes())
        coinbase = block.transactions[0]
        self.assertEqual(EXPECTED_SEGWIT_BLOCK_HASH, block.header.block_hash)
        self.assertEqual(EXPECTED_SEGWIT_MERKLE_ROOT, block.header.merkle_root)
        self.assertEqual(1, len(block.transactions))
        self.assertTrue(coinbase.has_witness)
        self.assertNotEqual(coinbase.full, coinbase.stripped)
        self.assertEqual(EXPECTED_SEGWIT_MERKLE_ROOT, coinbase.txid)
        self.assertNotEqual(coinbase.txid, coinbase.wtxid)
        self.assertEqual(block.header.merkle_root_internal, coinbase.txid_internal)

    def test_compact_target(self) -> None:
        target = target_from_compact(0x1B04864C)
        self.assertEqual(
            "000000000004864c000000000000000000000000000000000000000000000000",
            f"{target:064x}",
        )
        with self.assertRaises(BitcoinFormatError):
            target_from_compact(0x1B84864C)


class ArtifactImporterTests(unittest.TestCase):
    def test_import_verified_artifact(self) -> None:
        artifact = import_raw_block(fixture_bytes(), height=100000)
        self.assertEqual("artifactpool.block-artifact", artifact["schema"])
        self.assertEqual(1, artifact["schema_version"])
        self.assertEqual(EXPECTED_BLOCK_HASH, artifact["block"]["hash"])
        self.assertEqual(100000, artifact["block"]["height"])
        self.assertEqual(EXPECTED_COINBASE_TXID, artifact["coinbase"]["txid"])
        self.assertTrue(artifact["verification"]["artifact_verified"])
        self.assertTrue(artifact["verification"]["header_reconstructed"])
        self.assertTrue(artifact["verification"]["header_hash_matches_block"])
        self.assertTrue(artifact["proof"]["bitaxe_ticket_compatible"])

        replay = artifact["replay"]
        reconstructed = bytes.fromhex(
            replay["coinbase1"]
            + replay["extranonce1"]
            + replay["winning_extranonce2"]
            + replay["coinbase2"]
        )
        self.assertEqual(bytes.fromhex(artifact["coinbase"]["stripped_hex"]), reconstructed)
        self.assertEqual(1, replay["extranonce2_size"])
        self.assertEqual(2, replay["first_counter_value"])

        coinbase_txid = sha256d(reconstructed)
        root = fold_merkle_branch(
            coinbase_txid,
            [bytes.fromhex(item) for item in artifact["coinbase_merkle_branch"]],
        )
        header = artifact["block"]["header"]
        reconstructed_header = b"".join(
            (
                int(header["version_hex"], 16).to_bytes(4, "little"),
                bytes.fromhex(header["previous_block_hash_internal_hex"]),
                root,
                int(header["ntime_hex"], 16).to_bytes(4, "little"),
                int(header["nbits"], 16).to_bytes(4, "little"),
                int(header["nonce_hex"], 16).to_bytes(4, "little"),
            )
        )
        self.assertEqual(bytes.fromhex(header["raw_hex"]), reconstructed_header)
        self.assertEqual(EXPECTED_BLOCK_HASH, display_hash(sha256d(reconstructed_header)))

    def test_import_is_deterministic(self) -> None:
        first = import_raw_block(fixture_bytes(), height=100000)
        second = import_raw_block(fixture_bytes(), height=100000)
        self.assertEqual(
            json.dumps(first, sort_keys=True, separators=(",", ":")),
            json.dumps(second, sort_keys=True, separators=(",", ":")),
        )

    def test_import_segwit_artifact(self) -> None:
        artifact = import_raw_block(segwit_fixture_bytes(), height=845484)
        self.assertEqual(EXPECTED_SEGWIT_BLOCK_HASH, artifact["block"]["hash"])
        self.assertTrue(artifact["coinbase"]["has_witness"])
        self.assertEqual([], artifact["coinbase_merkle_branch"])
        self.assertEqual("00", artifact["replay"]["winning_extranonce2"])
        self.assertEqual(0, artifact["replay"]["first_counter_value"])
        self.assertTrue(artifact["verification"]["artifact_verified"])

    def test_electrum_minimum_data_matches_full_block_import(self) -> None:
        raw = fixture_bytes()
        block = parse_block(raw)
        hashes = [transaction.txid_internal for transaction in block.transactions]
        coinbase = block.transactions[0]
        from_raw = import_raw_block(raw, height=100000)
        from_electrum = import_electrum_data(
            header_hex=block.header.raw.hex(),
            coinbase_tx_hex=coinbase.full.hex(),
            coinbase_txid=coinbase.txid,
            merkle_branch_txids=[
                display_hash(item) for item in merkle_branch(hashes, 0)
            ],
            height=100000,
        )
        self.assertEqual(from_raw, from_electrum)

    def test_electrum_import_rejects_bad_proof(self) -> None:
        block = parse_block(fixture_bytes())
        coinbase = block.transactions[0]
        with self.assertRaisesRegex(ArtifactImportError, "Merkle proof"):
            import_electrum_data(
                header_hex=block.header.raw.hex(),
                coinbase_tx_hex=coinbase.full.hex(),
                coinbase_txid=coinbase.txid,
                merkle_branch_txids=["00" * 32],
                height=100000,
            )

    def test_rejects_corrupted_transactions(self) -> None:
        corrupted = bytearray(fixture_bytes())
        corrupted[-10] ^= 1
        with self.assertRaisesRegex(ArtifactImportError, "Merkle root"):
            import_raw_block(bytes(corrupted), height=100000)

    def test_cli_raw_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "block-100000.json"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "artifactpool.cli",
                    "--raw-file",
                    str(FIXTURE),
                    "--height",
                    "100000",
                    "--output",
                    str(output),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            artifact = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(EXPECTED_BLOCK_HASH, artifact["block"]["hash"])


class ElectrumClientTests(unittest.TestCase):
    def test_parse_server_address(self) -> None:
        self.assertEqual(("electrum.example", 50001), parse_server_address("electrum.example", use_ssl=False))
        self.assertEqual(("electrum.example", 50002), parse_server_address("electrum.example", use_ssl=True))
        self.assertEqual(("electrum.example", 51001), parse_server_address("electrum.example:51001", use_ssl=False))
        self.assertEqual(("::1", 50001), parse_server_address("[::1]:50001", use_ssl=False))
        with self.assertRaises(ElectrumError):
            parse_server_address("electrum.example:not-a-port", use_ssl=False)

    def test_electrs_tx_id_result_key(self) -> None:
        client = ElectrumClient("electrum.example:50001")
        results = iter(
            (
                "00" * 80,
                {"tx_id": EXPECTED_COINBASE_TXID, "merkle": []},
                "01000000",
            )
        )
        with patch.object(client, "call", side_effect=lambda *_args: next(results)):
            data = client.artifact_data(100000)
        self.assertEqual(EXPECTED_COINBASE_TXID, data.coinbase_txid)


if __name__ == "__main__":
    unittest.main()
