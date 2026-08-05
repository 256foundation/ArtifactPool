"""Build and load verified replay-artifact catalogs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from typing import Any, Callable

from .bitcoin import ParsedHeader, parse_header
from .electrum import ElectrumClient
from .importer import import_electrum_data
from .replay import ReplayArtifact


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
        return [ReplayArtifact.load(base / entry.path) for entry in self.entries]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as stream:
        stream.write(text)
        temporary = Path(stream.name)
    temporary.replace(path)


def load_catalog(path: Path) -> CatalogDocument:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"unable to load catalog {path}: {error}") from error
    if document.get("schema") != CATALOG_SCHEMA:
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


def _header(client: ElectrumClient, height: int) -> ParsedHeader:
    value = client.call("blockchain.block.header", height)
    if not isinstance(value, str):
        raise ValueError("Electrum returned a non-string block header")
    return parse_header(bytes.fromhex(value))


def height_at_or_after(client: ElectrumClient, timestamp: int, tip_height: int) -> int:
    """Find the first height whose header timestamp is at least ``timestamp``."""

    low = 0
    high = tip_height
    while low < high:
        middle = (low + high) // 2
        if _header(client, middle).timestamp < timestamp:
            low = middle + 1
        else:
            high = middle
    return low


def scan_headers(
    client: ElectrumClient,
    start_height: int,
    end_height: int,
) -> list[tuple[int, ParsedHeader]]:
    if start_height < 0 or end_height < start_height:
        raise ValueError("invalid catalog height range")
    headers: list[tuple[int, ParsedHeader]] = []
    current = start_height
    while current <= end_height:
        wanted = min(HEADER_BATCH_SIZE, end_height - current + 1)
        result = client.call("blockchain.block.headers", current, wanted)
        if not isinstance(result, dict) or not isinstance(result.get("hex"), str):
            raise ValueError("Electrum returned malformed batched headers")
        raw = bytes.fromhex(result["hex"])
        count = int(result.get("count", 0))
        if count <= 0 or len(raw) != count * 80:
            raise ValueError("Electrum returned an incomplete header batch")
        for offset in range(count):
            begin = offset * 80
            headers.append((current + offset, parse_header(raw[begin : begin + 80])))
        current += count
    return headers


def build_catalog(
    client: ElectrumClient,
    *,
    output_dir: Path,
    start_height: int,
    end_height: int,
    nonce_byte_max: int = 4,
    required_extranonce1: str = "00000000",
    required_winning_extranonce2: str = "00",
    max_artifacts: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> Path:
    if not 0 <= nonce_byte_max <= 0xFF:
        raise ValueError("nonce-byte maximum must fit in one byte")
    headers = scan_headers(client, start_height, end_height)
    candidates = [
        (height, header)
        for height, header in headers
        if ((header.nonce >> 8) & 0xFF) <= nonce_byte_max
    ]
    if max_artifacts is not None:
        candidates = candidates[:max_artifacts]
    artifacts_dir = output_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for position, (height, header) in enumerate(candidates, 1):
        artifact_path = artifacts_dir / f"block-{height}.json"
        if artifact_path.exists():
            artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        else:
            data = client.artifact_data(height)
            artifact = import_electrum_data(
                header_hex=data.header_hex,
                coinbase_tx_hex=data.coinbase_tx_hex,
                coinbase_txid=data.coinbase_txid,
                merkle_branch_txids=data.merkle_branch_txids,
                height=height,
            )
        replay = artifact["replay"]
        if (
            replay["extranonce1"] != required_extranonce1
            or replay["winning_extranonce2"] != required_winning_extranonce2
        ):
            continue
        rendered = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
        _atomic_write(artifact_path, rendered)
        entries.append(
            {
                "path": str(artifact_path.relative_to(output_dir)),
                "height": height,
                "hash": artifact["block"]["hash"],
                "ntime": header.timestamp,
                "nonce": f"{header.nonce:08x}",
                "nonce_byte": (header.nonce >> 8) & 0xFF,
                "network_difficulty": artifact["proof"]["network_difficulty"],
            }
        )
        if progress is not None and (position == 1 or position % 25 == 0):
            progress(
                f"processed {position}/{len(candidates)} candidates; "
                f"kept {len(entries)}"
            )
    if not entries:
        raise ValueError("no artifacts matched the catalog compatibility profile")
    index = {
        "schema": CATALOG_SCHEMA,
        "schema_version": CATALOG_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "start_height": start_height,
        "end_height": end_height,
        "start_time": headers[0][1].timestamp,
        "end_time": headers[-1][1].timestamp,
        "profile": {
            "name": "gamma601-v2.11-empirical",
            "nonce_byte_max": nonce_byte_max,
            "required_extranonce1": required_extranonce1,
            "required_winning_extranonce2": required_winning_extranonce2,
            "version_mask": "0000e000",
            "version_bits_mode": "bip310",
            "difficulty": 256,
        },
        "scanned_headers": len(headers),
        "header_candidates": len(candidates),
        "artifact_count": len(entries),
        "artifacts": entries,
    }
    index_path = output_dir / "catalog.json"
    _atomic_write(index_path, json.dumps(index, indent=2, sort_keys=True) + "\n")
    return index_path
