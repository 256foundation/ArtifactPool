"""Build and load verified replay-artifact catalogs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from typing import Any, Callable, Iterator, Protocol

from .bitcoin import ParsedHeader, decimal_string, difficulty_for_target, parse_header
from .electrum import ElectrumClient
from .importer import import_electrum_data, import_raw_block
from .replay import DIFFICULTY_ONE_TARGET, ReplayArtifact, ReplayArtifactError
from .rpc import BitcoinRPC


CATALOG_SCHEMA = "artifactpool.catalog"
CATALOG_VERSION = 1
HEADER_BATCH_SIZE = 2016


@dataclass(frozen=True)
class CatalogEntry:
    path: str
    height: int
    block_hash: str
    ntime: int
    nonce: int


@dataclass(frozen=True)
class CatalogDocument:
    path: Path
    entries: tuple[CatalogEntry, ...]
    metadata: dict[str, Any]

    def load_artifacts(self) -> list[ReplayArtifact]:
        base = self.path.parent
        artifacts = []
        for entry in self.entries:
            artifact = ReplayArtifact.load(base / entry.path)
            if (artifact.height, artifact.block_hash, artifact.ntime, artifact.winning_nonce) != (
                entry.height, entry.block_hash, entry.ntime, entry.nonce
            ):
                raise ValueError(f"artifact {entry.path} does not match its catalog entry")
            artifacts.append(artifact)
        return artifacts


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_catalog(path: Path) -> CatalogDocument:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"unable to load catalog {path}: {error}") from error
    if not isinstance(document, dict) or document.get("schema") != CATALOG_SCHEMA:
        raise ValueError("unsupported catalog schema")
    if document.get("schema_version") != CATALOG_VERSION:
        raise ValueError("unsupported catalog schema version")
    raw_entries = document.get("artifacts")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("catalog must contain at least one artifact")
    entries: list[CatalogEntry] = []
    for index, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise ValueError(f"catalog artifact {index} must be an object")
        try:
            entry = CatalogEntry(
                path=str(item["path"]),
                height=int(item["height"]),
                block_hash=str(item["hash"]),
                ntime=int(item["ntime"]),
                nonce=int(str(item["nonce"]), 16),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"catalog artifact {index} is malformed") from error
        entries.append(entry)
    metadata = {key: value for key, value in document.items() if key != "artifacts"}
    return CatalogDocument(path=path, entries=tuple(entries), metadata=metadata)


class CatalogSource(Protocol):
    def tip(self) -> dict[str, Any]:
        ...

    def headers(self, start_height: int, end_height: int) -> Iterator[tuple[int, ParsedHeader]]:
        ...

    def artifact(self, height: int, header: ParsedHeader) -> dict[str, Any]:
        ...


class ElectrumCatalogSource:
    def __init__(self, client: ElectrumClient):
        self.client = client

    def tip(self) -> dict[str, Any]:
        server = self.client.negotiate()
        tip = self.client.call("blockchain.headers.subscribe")
        if not isinstance(tip, dict) or type(tip.get("height")) is not int or not isinstance(
            tip.get("hex"), str
        ) or tip["height"] < 0:
            raise ValueError("Electrum returned an invalid chain tip")
        header = parse_header(bytes.fromhex(tip["hex"]))
        return {"height": tip["height"], "timestamp": header.timestamp, "server": server}

    def headers(self, start_height: int, end_height: int) -> Iterator[tuple[int, ParsedHeader]]:
        current = start_height
        while current <= end_height:
            wanted = min(HEADER_BATCH_SIZE, end_height - current + 1)
            result = self.client.call("blockchain.block.headers", current, wanted)
            if not isinstance(result, dict) or not isinstance(result.get("hex"), str):
                raise ValueError("Electrum returned malformed batched headers")
            raw = bytes.fromhex(result["hex"])
            count = result.get("count")
            if type(count) is not int or not 0 < count <= wanted or len(raw) != count * 80:
                raise ValueError("Electrum returned an invalid header batch size")
            for offset in range(count):
                begin = offset * 80
                yield current + offset, parse_header(raw[begin : begin + 80])
            current += count

    def artifact(self, height: int, header: ParsedHeader) -> dict[str, Any]:
        data = self.client.artifact_data(height, header_hex=header.raw.hex())
        return import_electrum_data(
            header_hex=data.header_hex,
            coinbase_tx_hex=data.coinbase_tx_hex,
            coinbase_txid=data.coinbase_txid,
            merkle_branch_txids=data.merkle_branch_txids,
            height=height,
        )


class BitcoinCoreCatalogSource:
    def __init__(self, client: BitcoinRPC):
        self.client = client

    def tip(self) -> dict[str, Any]:
        info = self.client.call("getblockchaininfo")
        if not isinstance(info, dict) or info.get("chain") != "main":
            raise ValueError("Bitcoin Core is not serving Bitcoin mainnet")
        if type(info.get("blocks")) is not int or info["blocks"] < 0:
            raise ValueError("Bitcoin Core returned an invalid chain tip")
        result = {"height": info["blocks"], "server": "Bitcoin Core"}
        if info.get("pruned") and type(info.get("pruneheight")) is int:
            result["prune_height"] = info["pruneheight"]
        return result

    def headers(self, start_height: int, end_height: int) -> Iterator[tuple[int, ParsedHeader]]:
        for height in range(start_height, end_height + 1):
            block_hash = self.client.call("getblockhash", height)
            header_hex = self.client.call("getblockheader", block_hash, False)
            if not isinstance(header_hex, str):
                raise ValueError("Bitcoin Core returned a non-string block header")
            header = parse_header(bytes.fromhex(header_hex))
            if header.block_hash != block_hash:
                raise ValueError("Bitcoin Core returned a mismatched block header")
            yield height, header

    def artifact(self, height: int, header: ParsedHeader) -> dict[str, Any]:
        raw, _ = self.client.raw_block(header.block_hash)
        return import_raw_block(raw, height=height)


def build_catalog(
    client: ElectrumClient,
    *,
    progress: Callable[[str], None] | None = None,
    **options: Any,
) -> Path:
    """Build a catalog using an already connected Electrum client."""
    def report(scan: dict[str, int]) -> None:
        count = scan["scanned_headers"]
        if progress is not None and (count == 1 or count % HEADER_BATCH_SIZE == 0):
            progress(f"scanned {count} headers; kept {scan['artifact_count']} artifacts")

    return build_catalog_from_source(ElectrumCatalogSource(client), progress=report, **options)


def build_catalog_from_source(
    source: CatalogSource,
    *,
    output_dir: Path,
    start_height: int,
    end_height: int,
    nonce_byte_max: int = 4,
    required_extranonce1: str = "00000000",
    required_winning_extranonce2: str = "00",
    difficulty: int = 256,
    max_artifacts: int | None = None,
    progress: Callable[[dict[str, int]], None] | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> Path:
    if start_height < 0 or end_height < start_height:
        raise ValueError("invalid catalog height range")
    if not 0 <= nonce_byte_max <= 0xFF:
        raise ValueError("nonce-byte maximum must fit in one byte")
    if difficulty <= 0 or (max_artifacts is not None and max_artifacts <= 0):
        raise ValueError("difficulty and artifact limit must be positive")

    scan = {"scanned_headers": 0, "header_candidates": 0, "artifact_count": 0}
    entries: list[dict[str, Any]] = []
    previous_hash = None
    start_time = None
    share_target = DIFFICULTY_ONE_TARGET // difficulty
    headers = iter(source.headers(start_height, end_height))
    for expected_height in range(start_height, end_height + 1):
        if check_cancelled is not None:
            check_cancelled()
        try:
            height, header = next(headers)
        except StopIteration as error:
            raise ValueError("block source ended before the requested height") from error
        if height != expected_height or (
            previous_hash is not None and header.previous_hash_internal != previous_hash
        ):
            raise ValueError(f"inconsistent header chain at height {expected_height}; retry the search")
        previous_hash = header.hash_internal
        if start_time is None:
            start_time = header.timestamp
        scan["scanned_headers"] += 1
        nonce_byte = (header.nonce >> 8) & 0xFF
        if nonce_byte <= nonce_byte_max and int.from_bytes(header.hash_internal, "little") <= share_target:
            scan["header_candidates"] += 1
            artifact_path = output_dir / "artifacts" / f"block-{height}-{header.block_hash}.json"
            verified = None
            artifact = None
            if artifact_path.exists():
                try:
                    verified = ReplayArtifact.load(artifact_path)
                except (ReplayArtifactError, ValueError):
                    pass
            if verified is None or verified.header_raw != header.raw or verified.height != height:
                artifact = source.artifact(height, header)
                verified = ReplayArtifact.from_dict(artifact)
                if verified.header_raw != header.raw or verified.height != height:
                    raise ValueError(f"imported block does not match the header at height {height}")
            if (
                verified.extranonce1.hex() == required_extranonce1
                and verified.winning_extranonce2.hex() == required_winning_extranonce2
            ):
                if artifact is not None:
                    atomic_write(artifact_path, json.dumps(artifact, indent=2, sort_keys=True) + "\n")
                entries.append(
                    {
                        "path": str(artifact_path.relative_to(output_dir)),
                        "height": height,
                        "hash": verified.block_hash,
                        "ntime": header.timestamp,
                        "nonce": f"{header.nonce:08x}",
                        "nonce_byte": nonce_byte,
                        "network_difficulty": decimal_string(difficulty_for_target(verified.historical_target)),
                    }
                )
                scan["artifact_count"] += 1
        if progress is not None:
            progress(scan)
        if max_artifacts is not None and len(entries) >= max_artifacts:
            break
    if not entries:
        raise ValueError("no artifacts matched the catalog compatibility profile")

    index = {
        "schema": CATALOG_SCHEMA,
        "schema_version": CATALOG_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "start_height": start_height,
        "end_height": height,
        "requested_end_height": end_height,
        "start_time": start_time,
        "end_time": header.timestamp,
        "profile": {
            "name": "gamma601-v2.11-empirical",
            "nonce_byte_max": nonce_byte_max,
            "required_extranonce1": required_extranonce1,
            "required_winning_extranonce2": required_winning_extranonce2,
            "version_mask": "0000e000",
            "version_bits_mode": "bip310",
            "difficulty": difficulty,
        },
        **scan,
        "artifacts": entries,
    }
    if check_cancelled is not None:
        check_cancelled()
    index_path = output_dir / "catalog.json"
    atomic_write(index_path, json.dumps(index, indent=2, sort_keys=True) + "\n")
    return index_path
