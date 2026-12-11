"""Persist operator settings and build verified catalogs off the pool event loop."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import re
import secrets
from shutil import rmtree
from threading import Event
import time
from typing import Any, Iterator
from urllib.parse import urlsplit

from .catalog import (
    BitcoinCoreCatalogSource,
    CatalogSource,
    ElectrumCatalogSource,
    atomic_write,
    build_catalog_from_source,
    load_catalog,
)
from .electrum import ElectrumClient, ElectrumError, parse_server_address
from .replay import ReplayArtifact
from .rpc import BitcoinRPC, BitcoinRPCError
from .stratum import StratumServer


LOGGER = logging.getLogger("artifactpool.operator")
NODE_TIMEOUT = 10
BUILD_ID = re.compile(r"[a-f0-9]{24}")
DEFAULT_START_HEIGHT = 845123
NODE_ERRORS = (BitcoinRPCError, ElectrumError, OSError, ValueError)


@dataclass(frozen=True)
class NodeSettings:
    kind: str = "electrum"
    endpoint: str = ""
    tls: bool = False
    cookie_path: str = ""

    @classmethod
    def parse(cls, data: dict[str, Any]) -> NodeSettings:
        kind = data.get("kind")
        endpoint = data.get("endpoint")
        if kind not in ("core", "electrum") or not isinstance(endpoint, str):
            raise ValueError("Choose a node type and enter its address.")
        endpoint = endpoint.strip()
        if not endpoint or len(endpoint) > 2048 or any(c.isspace() for c in endpoint):
            raise ValueError("Enter a valid node address.")
        if kind == "electrum":
            tls = data.get("tls", False)
            if type(tls) is not bool:
                raise ValueError("Electrum TLS must be on or off.")
            parse_server_address(endpoint, use_ssl=tls)
            return cls(kind, endpoint, tls)
        url = urlsplit(endpoint)
        if (
            url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or url.path not in ("", "/")
            or url.port == 0
        ):
            raise ValueError("Enter a Bitcoin Core HTTP(S) URL without credentials or a path.")
        cookie = data.get("cookie_path", "")
        if not isinstance(cookie, str) or len(cookie) > 2048 or "\x00" in cookie:
            raise ValueError("Enter a valid cookie file path.")
        return cls(kind, endpoint, cookie_path=cookie.strip())

    @contextmanager
    def connect(self) -> Iterator[CatalogSource]:
        if not self.endpoint:
            raise ValueError("Save a node address before connecting.")
        if self.kind == "electrum":
            with ElectrumClient(self.endpoint, use_ssl=self.tls, timeout=NODE_TIMEOUT) as client:
                yield ElectrumCatalogSource(client)
        else:
            yield BitcoinCoreCatalogSource(
                BitcoinRPC(
                    self.endpoint,
                    cookie_path=Path(self.cookie_path) if self.cookie_path else None,
                    username=os.environ.get("BITCOIN_RPC_USER"),
                    password=os.environ.get("BITCOIN_RPC_PASSWORD"),
                    timeout=NODE_TIMEOUT,
                )
            )


@dataclass(frozen=True)
class SearchSettings:
    start_height: int = DEFAULT_START_HEIGHT
    end_height: int | None = None
    nonce_byte_max: int = 4
    max_artifacts: int | None = 100

    @classmethod
    def parse(cls, data: dict[str, Any]) -> SearchSettings:
        start = data.get("start_height")
        end = data.get("end_height")
        nonce = data.get("nonce_byte_max", 4)
        maximum = data.get("max_artifacts")
        if type(start) is not int or start < 0:
            raise ValueError("Start height must be a nonnegative integer.")
        if end is not None and (type(end) is not int or end < start):
            raise ValueError("End height must be at least the start height.")
        if type(nonce) is not int or not 0 <= nonce <= 255:
            raise ValueError("Nonce byte maximum must be an integer from 0 through 255.")
        if maximum is not None and (type(maximum) is not int or maximum < 1):
            raise ValueError("Maximum artifacts must be a positive integer.")
        return cls(start, end, nonce, maximum)


class SearchCancelled(Exception):
    pass


class Operator:
    def __init__(self, path: Path):
        self.path = path
        self.state: dict[str, Any] = {
            "node": asdict(NodeSettings()),
            "search": asdict(SearchSettings()),
            "latest_build": None,
            "active_build": None,
        }
        if path.exists():
            config = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                raise ValueError("operator settings must be a JSON object")
            for field in self.state.keys() & config.keys():
                self.state[field] = config[field]
            if not all(isinstance(self.state[field], dict) for field in ("node", "search")):
                raise ValueError("operator node and search settings must be JSON objects")
        self.probe: dict[str, Any] = {"status": "idle"}
        self.search: dict[str, Any] = {"status": "idle"}
        self._task: asyncio.Task[None] | None = None
        self._cancelled = Event()
        self.server: StratumServer
        self.rotation_seconds: float
        self.advance_on_rediscovery: bool

    def bind(
        self,
        server: StratumServer,
        fallback: list[ReplayArtifact],
        *,
        rotation_seconds: float,
        advance_on_rediscovery: bool,
        fallback_rotation: float,
        fallback_version_mask: int,
        fallback_version_bits_mode: str,
    ) -> None:
        self.server = server
        self.fallback = fallback
        self.rotation_seconds = rotation_seconds
        self.advance_on_rediscovery = advance_on_rediscovery
        self.fallback_rotation = fallback_rotation
        self.fallback_version_mask = fallback_version_mask
        self.fallback_version_bits_mode = fallback_version_bits_mode

    def _save(self, **changes: Any) -> None:
        updated = {**self.state, **changes}
        atomic_write(self.path, json.dumps(updated, indent=2) + "\n")
        self.state = updated

    def _catalog_path(self, build_id: str) -> Path:
        if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
            raise ValueError("invalid web catalog identifier")
        return self.path.with_suffix(".catalogs") / build_id / "catalog.json"

    def active_artifacts(self) -> list[ReplayArtifact] | None:
        build_id = self.state["active_build"]
        return load_catalog(self._catalog_path(build_id)).load_artifacts() if build_id else None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def snapshot(self) -> dict[str, Any]:
        return {
            **self.state, "probe": self.probe, "scan": self.search,
            "busy": self.busy, "startup_empty": not self.fallback,
        }

    def _assert_idle(self) -> None:
        if self.busy:
            raise ValueError("Wait for the current node operation to finish.")

    def node(self) -> NodeSettings:
        if not self.state["node"].get("endpoint"):
            raise ValueError("Save a node address before connecting.")
        return NodeSettings.parse(self.state["node"])

    def update_node(self, data: dict[str, Any]) -> None:
        self._assert_idle()
        node = NodeSettings.parse(data)
        self._save(node=asdict(node))
        self.probe = {"status": "idle"}

    def test_node(self, data: dict[str, Any]) -> None:
        self._assert_idle()
        node = NodeSettings.parse(data) if data else self.node()
        self.probe = {"status": "checking"}
        self._task = asyncio.create_task(self._probe(node))

    async def _probe(self, settings: NodeSettings) -> None:
        def check() -> dict[str, Any]:
            with settings.connect() as source:
                return source.tip()

        try:
            result = await asyncio.to_thread(check)
            self.probe = {"status": "connected", **result}
        except NODE_ERRORS as error:
            self.probe = {"status": "failed", "message": str(error)}
        except Exception:
            LOGGER.exception("Node test failed")
            self.probe = {"status": "failed", "message": "Unexpected node test error."}

    def start_search(self, data: dict[str, Any]) -> None:
        self._assert_idle()
        node = self.node()
        settings = SearchSettings.parse(data)
        self._save(search=asdict(settings))
        self._cancelled.clear()
        self.search = {"status": "running", "scanned_headers": 0, "artifact_count": 0}
        self._task = asyncio.create_task(self._run_search(node, settings))

    def cancel_search(self) -> None:
        if self.search["status"] == "running":
            self._cancelled.set()
            self.search["status"] = "cancelling"

    async def _run_search(self, node: NodeSettings, settings: SearchSettings) -> None:
        loop = asyncio.get_running_loop()
        build_id = secrets.token_hex(12)
        path = self._catalog_path(build_id)
        difficulty = max(256, self.server.difficulty)
        next_update = 0.0
        latest_scan = {}

        def update(scan: dict[str, int]) -> None:
            self.search.update(scan)

        def progress(scan: dict[str, int]) -> None:
            nonlocal next_update, latest_scan
            latest_scan = scan
            now = time.monotonic()
            if now >= next_update:
                loop.call_soon_threadsafe(update, scan.copy())
                next_update = now + 0.25

        def check_cancelled() -> None:
            if self._cancelled.is_set():
                raise SearchCancelled

        def build() -> dict[str, Any]:
            with node.connect() as source:
                tip = source.tip()
                end_height = tip["height"] if settings.end_height is None else settings.end_height
                if end_height > tip["height"]:
                    raise ValueError(f"End height exceeds the node tip ({tip['height']:,}).")
                if settings.start_height > end_height:
                    raise ValueError(f"Start height exceeds the node tip ({tip['height']:,}).")
                if settings.start_height < tip.get("prune_height", 0):
                    raise ValueError(f"Bitcoin Core has pruned blocks below {tip['prune_height']:,}.")
                loop.call_soon_threadsafe(update, {"total_headers": end_height - settings.start_height + 1})
                build_catalog_from_source(
                    source, output_dir=path.parent, start_height=settings.start_height,
                    end_height=end_height, nonce_byte_max=settings.nonce_byte_max,
                    max_artifacts=settings.max_artifacts, difficulty=difficulty,
                    progress=progress, check_cancelled=check_cancelled,
                )
                return load_catalog(path).metadata

        try:
            metadata = await asyncio.to_thread(build)
            check_cancelled()
            result = {"id": build_id, **{
                key: metadata[key] for key in ("start_height", "end_height", "artifact_count", "created_at")
            }}
            self._save(latest_build=result)
            self.search.update(
                status="complete",
                scanned_headers=metadata["scanned_headers"],
                header_candidates=metadata["header_candidates"],
                artifact_count=metadata["artifact_count"],
            )
        except SearchCancelled:
            self.search["status"] = "cancelled"
        except NODE_ERRORS as error:
            self.search.update(status="failed", message=str(error))
        except Exception:
            LOGGER.exception("Catalog search failed")
            self.search.update(status="failed", message="Unexpected catalog search error.")
        finally:
            if self.search["status"] != "complete":
                self.search.update(latest_scan)
                await asyncio.to_thread(rmtree, path.parent, ignore_errors=True)

    async def activate(self, build_id: str | None) -> None:
        self._assert_idle()
        if build_id == self.state["active_build"]:
            return
        self._task = asyncio.current_task()
        try:
            if build_id is None:
                artifacts = self.fallback
                rotation = self.fallback_rotation
                mask = self.fallback_version_mask
                mode = self.fallback_version_bits_mode
            else:
                latest = self.state["latest_build"]
                if latest is None or build_id != latest["id"]:
                    raise ValueError("The catalog is no longer the latest search result.")

                def load_verified() -> list[ReplayArtifact]:
                    catalog = load_catalog(self._catalog_path(build_id)).load_artifacts()
                    StratumServer.verify_catalog(catalog, self.server.difficulty)
                    return catalog

                artifacts = await asyncio.to_thread(load_verified)
                rotation = self.rotation_seconds
                mask = 0xE000
                mode = "bip310"
            await self.server.replace_catalog(
                artifacts,
                rotation_seconds=rotation,
                advance_on_rediscovery=bool(rotation) and self.advance_on_rediscovery,
                version_mask=mask,
                version_bits_mode=mode,
                persist=lambda: self._save(active_build=build_id),
            )
        finally:
            self._task = None

    async def stop(self) -> None:
        self._cancelled.set()
        task = self._task
        if task is not None:
            await task
