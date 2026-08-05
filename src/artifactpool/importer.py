"""Build and verify self-contained historical block replay artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .bitcoin import (
    BitcoinFormatError,
    ParsedHeader,
    ParsedTransaction,
    decimal_string,
    difficulty_for_hash,
    difficulty_for_target,
    fold_merkle_branch,
    merkle_branch,
    merkle_root,
    parse_block,
    parse_header,
    parse_transaction_bytes,
    sha256d,
    target_from_compact,
)


ARTIFACT_SCHEMA = "artifactpool.block-artifact"
ARTIFACT_SCHEMA_VERSION = 1
BITAXE_TICKET_DIFFICULTY = 256


class ArtifactImportError(ValueError):
    """Raised when a block cannot be converted into a verified artifact."""


@dataclass(frozen=True)
class ReplaySplit:
    coinbase1: bytes
    extranonce1: bytes
    winning_extranonce2: bytes
    coinbase2: bytes
    script_offset: int
    target_script_index: int
    bip34_prefix_size: int


def _probable_bip34_prefix_size(script_sig: bytes) -> int:
    """Return a conservative push-size prefix to avoid splitting block height.

    Pre-BIP34 coinbases often begin with a similar small push (commonly nBits).
    Avoiding that push is harmless and keeps the synthetic split in the pool's
    traditionally mutable portion of the script.
    """

    if not script_sig:
        return 0
    push_length = script_sig[0]
    if 1 <= push_length <= 5 and len(script_sig) >= push_length + 1:
        return push_length + 1
    return 0


def choose_replay_split(stripped_coinbase: bytes, script_offset: int, script_sig: bytes) -> ReplaySplit:
    """Choose a deterministic one-byte extranonce2 split inside scriptSig.

    A zero byte is preferred because current ESP-Miner begins at extranonce2
    zero. If none exists, the numerically smallest byte is selected so an
    incrementing one-byte counter reaches it quickly. Up to four preceding bytes
    become a fixed server extranonce1.
    """

    if not script_sig:
        raise ArtifactImportError("coinbase scriptSig is empty")

    safe_start = _probable_bip34_prefix_size(script_sig)
    if safe_start >= len(script_sig):
        safe_start = 0

    # Prefer a non-empty extranonce1 when the script has enough mutable bytes.
    minimum_prefix = 1 if len(script_sig) - safe_start >= 2 else 0
    candidate_indexes = list(range(safe_start + minimum_prefix, len(script_sig)))
    if not candidate_indexes:
        candidate_indexes = list(range(safe_start, len(script_sig)))

    target_index = min(
        candidate_indexes,
        key=lambda index: (
            script_sig[index] != 0,
            script_sig[index],
            max(0, 4 - (index - safe_start)),
            -index,
        ),
    )
    extranonce1_start = max(safe_start, target_index - 4)

    absolute_extranonce1_start = script_offset + extranonce1_start
    absolute_extranonce2_start = script_offset + target_index
    split = ReplaySplit(
        coinbase1=stripped_coinbase[:absolute_extranonce1_start],
        extranonce1=stripped_coinbase[
            absolute_extranonce1_start:absolute_extranonce2_start
        ],
        winning_extranonce2=stripped_coinbase[
            absolute_extranonce2_start : absolute_extranonce2_start + 1
        ],
        coinbase2=stripped_coinbase[absolute_extranonce2_start + 1 :],
        script_offset=script_offset,
        target_script_index=target_index,
        bip34_prefix_size=safe_start,
    )

    reconstructed = (
        split.coinbase1
        + split.extranonce1
        + split.winning_extranonce2
        + split.coinbase2
    )
    if reconstructed != stripped_coinbase:
        raise AssertionError("internal error: replay split did not reconstruct coinbase")
    return split


def _iso8601(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _build_artifact(
    header: ParsedHeader,
    coinbase: ParsedTransaction,
    branch: list[bytes],
    *,
    height: int | None,
) -> dict[str, Any]:
    """Build the canonical artifact from its minimum independently verifiable data."""

    if not coinbase.is_coinbase:
        raise ArtifactImportError("provided transaction is not a coinbase")
    computed_merkle_root = fold_merkle_branch(coinbase.txid_internal, branch)
    if computed_merkle_root != header.merkle_root_internal:
        raise ArtifactImportError(
            "coinbase Merkle proof does not match the block header"
        )

    try:
        target = target_from_compact(header.bits)
    except BitcoinFormatError as error:
        raise ArtifactImportError(str(error)) from error
    block_hash_value = int.from_bytes(header.hash_internal, "little")
    if block_hash_value > target:
        raise ArtifactImportError("block header hash does not satisfy its encoded target")

    split = choose_replay_split(
        coinbase.stripped,
        coinbase.first_input_script_offset,
        coinbase.first_input_script,
    )
    reconstructed_coinbase = (
        split.coinbase1
        + split.extranonce1
        + split.winning_extranonce2
        + split.coinbase2
    )

    reconstructed_header = b"".join(
        (
            (header.version & 0xFFFFFFFF).to_bytes(4, "little"),
            header.previous_hash_internal,
            computed_merkle_root,
            header.timestamp.to_bytes(4, "little"),
            header.bits.to_bytes(4, "little"),
            header.nonce.to_bytes(4, "little"),
        )
    )
    reconstructed_header_hash = sha256d(reconstructed_header)
    if reconstructed_header != header.raw:
        raise AssertionError("internal error: reconstructed header differs from raw header")
    if reconstructed_header_hash != header.hash_internal:
        raise AssertionError("internal error: reconstructed header hash differs from block hash")

    network_difficulty = difficulty_for_target(target)
    winning_hash_difficulty = difficulty_for_hash(header.hash_internal)

    return {
        "schema": ARTIFACT_SCHEMA,
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "block": {
            "hash": header.block_hash,
            "height": height,
            "header": {
                "raw_hex": header.raw.hex(),
                "version": header.version,
                "version_hex": f"{header.version & 0xFFFFFFFF:08x}",
                "previous_block_hash": header.previous_hash,
                "previous_block_hash_internal_hex": header.previous_hash_internal.hex(),
                "merkle_root": header.merkle_root,
                "merkle_root_internal_hex": header.merkle_root_internal.hex(),
                "ntime": header.timestamp,
                "ntime_hex": f"{header.timestamp:08x}",
                "ntime_iso8601": _iso8601(header.timestamp),
                "nbits": f"{header.bits:08x}",
                "nonce": header.nonce,
                "nonce_hex": f"{header.nonce:08x}",
            },
        },
        "coinbase": {
            "stripped_hex": coinbase.stripped.hex(),
            "full_hex": coinbase.full.hex(),
            "has_witness": coinbase.has_witness,
            "txid": coinbase.txid,
            "txid_internal_hex": coinbase.txid_internal.hex(),
            "wtxid": coinbase.wtxid,
            "script_sig_hex": coinbase.first_input_script.hex(),
            "script_sig_offset": coinbase.first_input_script_offset,
        },
        "coinbase_merkle_branch": [item.hex() for item in branch],
        "replay": {
            "strategy": "scriptSig-one-byte-extranonce2-v1",
            "coinbase1": split.coinbase1.hex(),
            "extranonce1": split.extranonce1.hex(),
            "winning_extranonce2": split.winning_extranonce2.hex(),
            "extranonce2_size": len(split.winning_extranonce2),
            "coinbase2": split.coinbase2.hex(),
            "script_sig_target_index": split.target_script_index,
            "avoided_prefix_size": split.bip34_prefix_size,
            "first_counter_value": int.from_bytes(split.winning_extranonce2, "little"),
        },
        "proof": {
            "target_hex": f"{target:064x}",
            "hash_value_hex": f"{block_hash_value:064x}",
            "network_difficulty": decimal_string(network_difficulty),
            "winning_hash_difficulty": decimal_string(winning_hash_difficulty),
            "bitaxe_ticket_difficulty": BITAXE_TICKET_DIFFICULTY,
            "bitaxe_ticket_compatible": winning_hash_difficulty
            >= BITAXE_TICKET_DIFFICULTY,
        },
        "verification": {
            "coinbase_reconstructed": reconstructed_coinbase == coinbase.stripped,
            "merkle_root_matches_header": computed_merkle_root
            == header.merkle_root_internal,
            "header_reconstructed": reconstructed_header == header.raw,
            "header_hash_matches_block": reconstructed_header_hash
            == header.hash_internal,
            "proof_of_work_valid": int.from_bytes(reconstructed_header_hash, "little")
            <= target,
            "artifact_verified": True,
        },
    }


def import_raw_block(raw_block: bytes, *, height: int | None = None) -> dict[str, Any]:
    """Parse, validate, and convert raw serialized block bytes into an artifact."""

    try:
        block = parse_block(raw_block)
    except BitcoinFormatError as error:
        raise ArtifactImportError(str(error)) from error

    transaction_hashes = [transaction.txid_internal for transaction in block.transactions]
    computed_merkle_root = merkle_root(transaction_hashes)
    if computed_merkle_root != block.header.merkle_root_internal:
        raise ArtifactImportError(
            "computed transaction Merkle root does not match the block header"
        )
    branch = merkle_branch(transaction_hashes, 0)
    return _build_artifact(
        block.header,
        block.transactions[0],
        branch,
        height=height,
    )


def import_electrum_data(
    *,
    header_hex: str,
    coinbase_tx_hex: str,
    coinbase_txid: str,
    merkle_branch_txids: list[str],
    height: int,
) -> dict[str, Any]:
    """Import the minimum artifact data returned by Electrum protocol 1.4.

    Electrum represents transaction hashes in conventional display order, while
    Stratum and Bitcoin Merkle calculations use their internal byte order.
    """

    try:
        header_raw = bytes.fromhex(header_hex)
        coinbase_raw = bytes.fromhex(coinbase_tx_hex)
        header = parse_header(header_raw)
        coinbase = parse_transaction_bytes(coinbase_raw)
        branch = [bytes.fromhex(item)[::-1] for item in merkle_branch_txids]
    except (BitcoinFormatError, ValueError) as error:
        raise ArtifactImportError(f"malformed Electrum artifact data: {error}") from error

    normalized_txid = coinbase_txid.lower()
    if len(normalized_txid) != 64:
        raise ArtifactImportError("Electrum coinbase TXID is not 32 bytes")
    if coinbase.txid != normalized_txid:
        raise ArtifactImportError(
            "raw coinbase TXID does not match Electrum's position-zero TXID"
        )
    if any(len(item) != 32 for item in branch):
        raise ArtifactImportError("Electrum Merkle branch contains a non-32-byte hash")

    return _build_artifact(header, coinbase, branch, height=height)
