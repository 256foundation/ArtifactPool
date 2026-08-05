"""Strict replay-artifact loading and submitted-share reconstruction."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .bitcoin import (
    decimal_string,
    difficulty_for_hash,
    display_hash,
    fold_merkle_branch,
    sha256d,
    target_from_compact,
)
from .importer import ARTIFACT_SCHEMA, ARTIFACT_SCHEMA_VERSION


DIFFICULTY_ONE_TARGET = target_from_compact(0x1D00FFFF)


class ReplayArtifactError(ValueError):
    """Raised when a replay artifact is malformed or internally inconsistent."""


@dataclass(frozen=True)
class ShareResult:
    accepted: bool
    reason: str | None
    hash: str
    difficulty: str
    header_hex: str
    merkle_root_internal_hex: str
    meets_historical_target: bool
    artifact_rediscovered: bool


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReplayArtifactError(f"{field} must be an object")
    return value


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ReplayArtifactError(f"{field} must be a string")
    return value


def _integer(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ReplayArtifactError(f"{field} must be an integer")
    return value


def _hex(value: Any, field: str, *, length: int | None = None) -> bytes:
    text = _string(value, field)
    try:
        payload = bytes.fromhex(text)
    except ValueError as error:
        raise ReplayArtifactError(f"{field} is malformed hex") from error
    if len(text) != len(payload) * 2:
        raise ReplayArtifactError(f"{field} must not contain whitespace")
    if length is not None and len(payload) != length:
        raise ReplayArtifactError(
            f"{field} must be {length} bytes, got {len(payload)}"
        )
    return payload


def _stratum_word_order(payload: bytes) -> bytes:
    """Convert header hash bytes to Stratum's 32-bit word-swapped order."""

    if len(payload) % 4:
        raise ValueError("Stratum word conversion requires 4-byte alignment")
    return b"".join(
        payload[offset : offset + 4][::-1]
        for offset in range(0, len(payload), 4)
    )


@dataclass(frozen=True)
class ReplayArtifact:
    block_hash: str
    height: int | None
    header_raw: bytes
    version: int
    previous_hash_internal: bytes
    historical_merkle_root_internal: bytes
    ntime: int
    nbits: int
    winning_nonce: int
    coinbase1: bytes
    extranonce1: bytes
    winning_extranonce2: bytes
    extranonce2_size: int
    coinbase2: bytes
    merkle_branch: tuple[bytes, ...]
    historical_target: int

    @property
    def job_id(self) -> str:
        height = "unknown" if self.height is None else str(self.height)
        return f"artifact-{height}-{self.block_hash[-8:]}"

    @classmethod
    def load(cls, path: Path) -> "ReplayArtifact":
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise ReplayArtifactError(f"unable to read artifact {path}: {error}") from error
        except json.JSONDecodeError as error:
            raise ReplayArtifactError(f"artifact {path} is invalid JSON: {error}") from error
        return cls.from_dict(document)

    @classmethod
    def from_dict(cls, document: Any) -> "ReplayArtifact":
        root = _object(document, "artifact")
        if root.get("schema") != ARTIFACT_SCHEMA:
            raise ReplayArtifactError("unsupported artifact schema")
        if root.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
            raise ReplayArtifactError("unsupported artifact schema version")

        block = _object(root.get("block"), "block")
        header = _object(block.get("header"), "block.header")
        replay = _object(root.get("replay"), "replay")
        branch_value = root.get("coinbase_merkle_branch")
        if not isinstance(branch_value, list):
            raise ReplayArtifactError("coinbase_merkle_branch must be an array")

        block_hash = _string(block.get("hash"), "block.hash").lower()
        if len(block_hash) != 64:
            raise ReplayArtifactError("block.hash must be 32 bytes")
        try:
            bytes.fromhex(block_hash)
        except ValueError as error:
            raise ReplayArtifactError("block.hash is malformed hex") from error

        height_value = block.get("height")
        if height_value is not None:
            height_value = _integer(height_value, "block.height")
            if height_value < 0:
                raise ReplayArtifactError("block.height cannot be negative")

        version_value = _integer(header.get("version"), "block.header.version")
        ntime = _integer(header.get("ntime"), "block.header.ntime")
        winning_nonce = _integer(header.get("nonce"), "block.header.nonce")
        try:
            version = int(
                _string(header.get("version_hex"), "block.header.version_hex"), 16
            )
            nbits = int(_string(header.get("nbits"), "block.header.nbits"), 16)
        except ValueError as error:
            raise ReplayArtifactError("block header contains malformed uint32 hex") from error
        if version_value & 0xFFFFFFFF != version:
            raise ReplayArtifactError("block.header.version and version_hex disagree")
        for field, number in (
            ("version_hex", version),
            ("ntime", ntime),
            ("nbits", nbits),
            ("nonce", winning_nonce),
        ):
            if not 0 <= number <= 0xFFFFFFFF:
                raise ReplayArtifactError(f"block.header.{field} is outside uint32")

        header_raw = _hex(header.get("raw_hex"), "block.header.raw_hex", length=80)
        previous_hash_internal = _hex(
            header.get("previous_block_hash_internal_hex"),
            "block.header.previous_block_hash_internal_hex",
            length=32,
        )
        historical_merkle_root_internal = _hex(
            header.get("merkle_root_internal_hex"),
            "block.header.merkle_root_internal_hex",
            length=32,
        )
        coinbase1 = _hex(replay.get("coinbase1"), "replay.coinbase1")
        extranonce1 = _hex(replay.get("extranonce1"), "replay.extranonce1")
        winning_extranonce2 = _hex(
            replay.get("winning_extranonce2"), "replay.winning_extranonce2"
        )
        extranonce2_size = _integer(
            replay.get("extranonce2_size"), "replay.extranonce2_size"
        )
        coinbase2 = _hex(replay.get("coinbase2"), "replay.coinbase2")
        if not 0 <= extranonce2_size <= 32:
            raise ReplayArtifactError("replay.extranonce2_size must be between 0 and 32")
        if len(winning_extranonce2) != extranonce2_size:
            raise ReplayArtifactError(
                "winning extranonce2 length differs from extranonce2_size"
            )
        merkle_branch = tuple(
            _hex(item, f"coinbase_merkle_branch[{index}]", length=32)
            for index, item in enumerate(branch_value)
        )

        try:
            historical_target = target_from_compact(nbits)
        except ValueError as error:
            raise ReplayArtifactError(f"invalid historical target: {error}") from error

        artifact = cls(
            block_hash=block_hash,
            height=height_value,
            header_raw=header_raw,
            version=version,
            previous_hash_internal=previous_hash_internal,
            historical_merkle_root_internal=historical_merkle_root_internal,
            ntime=ntime,
            nbits=nbits,
            winning_nonce=winning_nonce,
            coinbase1=coinbase1,
            extranonce1=extranonce1,
            winning_extranonce2=winning_extranonce2,
            extranonce2_size=extranonce2_size,
            coinbase2=coinbase2,
            merkle_branch=merkle_branch,
            historical_target=historical_target,
        )
        artifact._verify()
        return artifact

    def _header(
        self,
        *,
        extranonce2: bytes,
        ntime: int,
        nonce: int,
        version: int,
    ) -> tuple[bytes, bytes]:
        coinbase = self.coinbase1 + self.extranonce1 + extranonce2 + self.coinbase2
        coinbase_txid_internal = sha256d(coinbase)
        merkle_root_internal = fold_merkle_branch(
            coinbase_txid_internal, list(self.merkle_branch)
        )
        header = b"".join(
            (
                version.to_bytes(4, "little"),
                self.previous_hash_internal,
                merkle_root_internal,
                ntime.to_bytes(4, "little"),
                self.nbits.to_bytes(4, "little"),
                nonce.to_bytes(4, "little"),
            )
        )
        return header, merkle_root_internal

    def _verify(self) -> None:
        header, merkle_root = self._header(
            extranonce2=self.winning_extranonce2,
            ntime=self.ntime,
            nonce=self.winning_nonce,
            version=self.version,
        )
        if merkle_root != self.historical_merkle_root_internal:
            raise ReplayArtifactError("replay coinbase proof does not reproduce Merkle root")
        if header != self.header_raw:
            raise ReplayArtifactError("replay fields do not reproduce historical header")
        block_hash_internal = sha256d(header)
        if display_hash(block_hash_internal) != self.block_hash:
            raise ReplayArtifactError("reconstructed historical header hash is incorrect")
        if int.from_bytes(block_hash_internal, "little") > self.historical_target:
            raise ReplayArtifactError("historical header does not satisfy its target")

    def notify_params(
        self,
        *,
        clean_jobs: bool = True,
        version_mask: int = 0,
        version_bits_mode: str = "bip310",
        job_id: str | None = None,
    ) -> list[Any]:
        """Return canonical mining.notify parameters for this artifact."""

        if version_bits_mode == "bip310":
            notify_version = self.version & ~version_mask
        elif version_bits_mode == "bitaxe":
            notify_version = self.version
        else:
            raise ValueError("unsupported version-bits mode")

        return [
            self.job_id if job_id is None else job_id,
            _stratum_word_order(self.previous_hash_internal).hex(),
            self.coinbase1.hex(),
            self.coinbase2.hex(),
            [item.hex() for item in self.merkle_branch],
            f"{notify_version:08x}",
            f"{self.nbits:08x}",
            f"{self.ntime:08x}",
            clean_jobs,
        ]

    def validate_share(
        self,
        *,
        extranonce2: bytes,
        ntime: int,
        nonce: int,
        version_bits: int,
        version_mask: int,
        share_difficulty: int,
        version_bits_mode: str = "bip310",
    ) -> ShareResult:
        if len(extranonce2) != self.extranonce2_size:
            raise ValueError(
                f"extranonce2 must be {self.extranonce2_size} bytes"
            )
        for name, value in (
            ("ntime", ntime),
            ("nonce", nonce),
            ("version_bits", version_bits),
            ("version_mask", version_mask),
        ):
            if not 0 <= value <= 0xFFFFFFFF:
                raise ValueError(f"{name} must be a uint32")
        if share_difficulty <= 0:
            raise ValueError("share difficulty must be positive")
        if version_bits & ~version_mask:
            raise ValueError("version bits exceed the negotiated mask")

        if version_bits_mode == "bip310":
            effective_version = (self.version & ~version_mask) | (
                version_bits & version_mask
            )
        elif version_bits_mode == "bitaxe":
            effective_version = self.version | (version_bits & version_mask)
        else:
            raise ValueError("unsupported version-bits mode")
        header, merkle_root = self._header(
            extranonce2=extranonce2,
            ntime=ntime,
            nonce=nonce,
            version=effective_version,
        )
        hash_internal = sha256d(header)
        hash_value = int.from_bytes(hash_internal, "little")
        share_target = DIFFICULTY_ONE_TARGET // share_difficulty
        accepted = hash_value <= share_target
        artifact_rediscovered = header == self.header_raw
        return ShareResult(
            accepted=accepted,
            reason=None if accepted else "Low difficulty share",
            hash=display_hash(hash_internal),
            difficulty=decimal_string(difficulty_for_hash(hash_internal)),
            header_hex=header.hex(),
            merkle_root_internal_hex=merkle_root.hex(),
            meets_historical_target=hash_value <= self.historical_target,
            artifact_rediscovered=artifact_rediscovered,
        )
