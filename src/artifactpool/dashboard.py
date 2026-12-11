"""Dependency-free HTTP dashboard for live artifactPool state."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from functools import lru_cache
from ipaddress import ip_address
import json
from pathlib import Path
import re
import socket
from typing import Any
from urllib.parse import urlsplit

from .bitcoin import (
    decimal_string,
    difficulty_for_hash,
    difficulty_for_target,
    parse_transaction_bytes,
    sha256d,
)
from .operator import NODE_ERRORS, Operator
from .replay import ReplayArtifact
from .stratum import StratumServer
from .tracking import ArtifactTracker


MAX_REQUEST_SIZE = 16 * 1024
WEB_ROOT = Path(__file__).with_name("web")


def _interface_address(family: socket.AddressFamily) -> str:
    """Choose a local address for a listener bound to every interface."""
    route_probe = ("192.0.2.1", 9) if family == socket.AF_INET else ("2001:db8::1", 9)
    try:
        # Connecting a UDP socket selects a route without sending a packet.
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect(route_probe)
            return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1" if family == socket.AF_INET else "::1"


def miner_endpoint(
    listener: asyncio.AbstractServer, advertised_host: str | None = None,
) -> dict[str, Any] | None:
    endpoints = []
    for listener_socket in listener.sockets or ():
        address, port, *_ = listener_socket.getsockname()
        ip = ip_address(address)
        host = advertised_host or (_interface_address(listener_socket.family) if ip.is_unspecified else address)
        try:
            target_ip = ip_address(host)
        except ValueError:
            local_only = host.lower().rstrip(".") == "localhost"
        else:
            local_only = target_ip.is_loopback
        url_host = f"[{host.replace('%', '%25')}]" if ":" in host else host
        endpoints.append({
            "host": host,
            "port": port,
            "url": f"stratum+tcp://{url_host}:{port}",
            "local_only": local_only,
        })
    return min(endpoints, key=lambda item: (item["local_only"], ":" in item["host"]), default=None)


@lru_cache(maxsize=128)
def artifact_block_details(artifact: ReplayArtifact) -> dict[str, Any]:
    coinbase = parse_transaction_bytes(
        artifact.coinbase1
        + artifact.extranonce1
        + artifact.winning_extranonce2
        + artifact.coinbase2
    )
    script_sig = coinbase.first_input_script
    slash_tags = re.findall(rb"/[\x20-\x7e]{2,}/", script_sig)
    candidates = slash_tags or re.findall(rb"[\x20-\x7e]{4,}", script_sig)
    printable = [
        match.decode("ascii").strip()
        for match in candidates
        if match.decode("ascii").strip()
    ]
    return {
        "coinbase_message": " · ".join(printable) or "No printable pool tag",
        "script_sig_hex": script_sig.hex(),
        "script_sig_size": len(script_sig),
        "network_difficulty": decimal_string(
            difficulty_for_target(artifact.historical_target)
        ),
        "winning_hash_difficulty": decimal_string(
            difficulty_for_hash(sha256d(artifact.header_raw))
        ),
        "nbits": f"{artifact.nbits:08x}",
        "version": f"{artifact.version:08x}",
        "merkle_branch_depth": len(artifact.merkle_branch),
    }


class DashboardState:
    def __init__(
        self,
        server: StratumServer,
        artifacts: list[ReplayArtifact],
        tracker: ArtifactTracker | None,
        *,
        endpoint: dict[str, Any] | None = None,
    ):
        self.endpoint = endpoint
        self.server = server
        self.artifacts = artifacts
        self.tracker = tracker
        self._outcome_key = None
        self._outcomes = {}
        self._discoveries = None
        self._discovery_revision = None

    def snapshot(self) -> dict[str, Any]:
        runtime = self.server.runtime_status()
        catalog = getattr(self.server, "artifacts", self.artifacts)
        active_artifact = catalog[runtime["catalog_index"]] if catalog else None
        if self.tracker is not None:
            key = (self.tracker.revision, runtime["run_id"], runtime["pass"])
            if key != self._outcome_key:
                self._outcomes = self.tracker.artifact_outcomes(
                    {artifact.block_hash for artifact in catalog},
                    run_id=runtime["run_id"], catalog_pass=runtime["pass"],
                )
                self._outcome_key = key
            if self._discovery_revision != self.tracker.discovery_revision:
                self._discoveries = self.tracker.discovery_stats()
                self._discovery_revision = self.tracker.discovery_revision
        outcomes = self._outcomes
        active_sessions = {}
        for session in runtime["sessions"]:
            if session["worker"] and session["authorized"] and session["subscribed"]:
                active_sessions.setdefault(session["worker"], []).append(session)
        worker_names = sorted(set(outcomes) | set(active_sessions))
        current_workers = {
            worker for worker, sessions in active_sessions.items()
            if any(session["job_id"] == runtime["job_id"] for session in sessions)
        }
        by_hash: dict[str, dict[str, dict[str, Any]]] = {}
        for worker, worker_outcomes in outcomes.items():
            for block_hash, outcome in worker_outcomes.items():
                by_hash.setdefault(block_hash, {})[worker] = outcome
        if active_artifact is not None:
            for worker in current_workers:
                by_hash.setdefault(active_artifact.block_hash, {}).setdefault(worker, {})
        workers = []
        for worker in worker_names:
            worker_outcomes = outcomes.get(worker, {})
            sessions = active_sessions.get(worker, [])
            found = sum(1 for item in worker_outcomes.values() if item.get("current_found"))
            tested = sum(1 for item in worker_outcomes.values() if item.get("current_attempted"))
            current_outcome = worker_outcomes.get(active_artifact.block_hash, {}) if active_artifact else {}
            current = int(
                current_outcome.get("current_attempted", False)
                and not current_outcome.get("current_found", False)
                and worker in current_workers
            )
            not_found = max(0, tested - found - current)
            previous_tested = sum(
                1 for item in worker_outcomes.values() if item.get("previous_attempted")
            )
            previous_found = sum(
                1 for item in worker_outcomes.values() if item.get("previous_found")
            )
            workers.append(
                {
                    "worker": worker,
                    "connected": bool(sessions),
                    "sessions": sessions,
                    "tested": tested,
                    "found": found,
                    "not_found": not_found,
                    "current": current,
                    "previous_tested": previous_tested,
                    "previous_found": previous_found,
                    "total": len(catalog),
                    "completion_percent": round(tested * 100 / len(catalog), 1) if catalog else 0,
                }
            )
        artifacts = []
        for index, artifact in enumerate(catalog):
            item_outcomes = {}
            for worker, outcome in by_hash.get(artifact.block_hash, {}).items():
                is_current = index == runtime["catalog_index"] and worker in current_workers
                if outcome.get("current_found"):
                    status = "found"
                elif is_current:
                    status = "current"
                elif outcome.get("current_attempted"):
                    status = "not_found"
                else:
                    status = "pending"
                if outcome.get("previous_found"):
                    previous_status = "found"
                elif outcome.get("previous_attempted"):
                    previous_status = "not_found"
                else:
                    previous_status = "none"
                item_outcomes[worker] = {
                    "status": status,
                    "previous_status": previous_status,
                    **outcome,
                }
            artifacts.append(
                {
                    "index": index,
                    "height": artifact.height,
                    "hash": artifact.block_hash,
                    "ntime": artifact.ntime,
                    "nonce": f"{artifact.winning_nonce:08x}",
                    "current": index == runtime["catalog_index"],
                    "outcomes": item_outcomes,
                }
            )
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "runtime": runtime,
            "miner_endpoint": self.endpoint,
            "current_block": artifact_block_details(active_artifact) if active_artifact else None,
            "discoveries": self._discoveries,
            "workers": workers,
            "artifacts": artifacts,
        }


class DashboardServer:
    def __init__(self, state: DashboardState, operator: Operator | None = None):
        self.state = state
        self.operator = operator
        self._clients: set[asyncio.StreamWriter] = set()
        self.listener: asyncio.AbstractServer | None = None

    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        self.listener = await asyncio.start_server(
            self._handle, host, port, limit=MAX_REQUEST_SIZE
        )
        return self.listener

    async def stop(self) -> None:
        if self.listener is not None:
            self.listener.close()
        for writer in self._clients.copy():
            writer.close()
        if self.operator is not None:
            await self.operator.stop()
        if self.listener is not None:
            await self.listener.wait_closed()
            self.listener = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._clients.add(writer)
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            if len(request) > MAX_REQUEST_SIZE:
                raise asyncio.LimitOverrunError("request too large", len(request))
            request_line, *header_lines = request[:-4].decode("ascii").split("\r\n")
            method, target, version = request_line.split(" ")
            if version not in ("HTTP/1.0", "HTTP/1.1") or not target.startswith("/") or target.startswith("//"):
                raise ValueError("invalid request line")
            headers = {}
            for line in header_lines:
                key, value = line.split(":", 1)
                key = key.lower()
                if key in headers or not re.fullmatch(r"[a-z0-9!#$%&'*+.^_`|~-]+", key):
                    raise ValueError("invalid request header")
                headers[key] = value.strip()
            path = urlsplit(target).path
            if path == "/api/operator" or path.startswith("/api/operator/"):
                await self._operator_request(reader, writer, method, path, headers)
                return
            if method not in {"GET", "HEAD"}:
                await self._respond(writer, 405, b"Method not allowed", "text/plain")
                return
            if path == "/api/status":
                body = json.dumps(self.state.snapshot(), separators=(",", ":")).encode()
                content_type = "application/json; charset=utf-8"
            else:
                assets = {
                    "/": ("index.html", "text/html; charset=utf-8"),
                    "/favicon.png": ("favicon.png", "image/png"),
                    "/artifactpool-logo-icon.png": ("artifactpool-logo-icon.png", "image/png"),
                    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
                    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
                }
                if path not in assets:
                    await self._respond(writer, 404, b"Not found", "text/plain")
                    return
                filename, content_type = assets[path]
                body = (WEB_ROOT / filename).read_bytes()
            await self._respond(
                writer, 200, b"" if method == "HEAD" else body, content_type,
                content_length=len(body),
            )
        except asyncio.LimitOverrunError:
            await self._respond(writer, 431, b"Request too large", "text/plain")
        except (asyncio.IncompleteReadError, ValueError):
            await self._respond(writer, 400, b"Bad request", "text/plain")
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            self._clients.discard(writer)
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    @staticmethod
    def _local_operator(host: str, writer: asyncio.StreamWriter) -> bool:
        peer = writer.get_extra_info("peername")
        if not peer or not ip_address(peer[0]).is_loopback:
            return False
        try:
            url = urlsplit(f"http://{host}")
            if url.netloc != host or url.username is not None or url.port == 0:
                return False
            return url.hostname == "localhost" or ip_address(url.hostname).is_loopback
        except ValueError:
            return False

    async def _operator_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        method: str, path: str, headers: dict[str, str],
    ) -> None:
        async def respond(status: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, separators=(",", ":")).encode()
            await self._respond(writer, status, body, "application/json; charset=utf-8")

        operator = self.operator
        host = headers.get("host", "")
        if operator is None:
            await respond(404, {"error": "Operator controls are unavailable."})
            return
        if not self._local_operator(host, writer):
            await respond(403, {"error": "Open the dashboard on localhost to manage the pool."})
            return
        if path == "/api/operator" and method == "GET":
            await respond(200, operator.snapshot())
            return
        if method != "POST":
            await respond(405, {"error": "Method not allowed."})
            return
        if headers.get("origin") != f"http://{host}" or headers.get("content-type") != "application/json":
            await respond(403, {"error": "Use the local dashboard to change settings."})
            return
        try:
            length = headers.get("content-length", "")
            if "transfer-encoding" in headers or not length.isdecimal() or not 0 < int(length) <= MAX_REQUEST_SIZE:
                raise ValueError("Invalid request body length.")
            data = json.loads(await asyncio.wait_for(reader.readexactly(int(length)), 5))
            if not isinstance(data, dict):
                raise ValueError("Request body must be a JSON object.")
            if path == "/api/operator/node":
                operator.update_node(data)
            elif path == "/api/operator/check":
                operator.test_node(data)
            elif path == "/api/operator/search":
                operator.start_search(data)
            elif path == "/api/operator/cancel":
                operator.cancel_search()
            elif path == "/api/operator/activate":
                if "id" not in data:
                    raise ValueError("Specify the catalog to use.")
                await operator.activate(data["id"])
            else:
                await respond(404, {"error": "Not found."})
                return
        except NODE_ERRORS as error:
            await respond(400, {"error": str(error)})
            return
        await respond(200, operator.snapshot())

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str,
        *,
        content_length: int | None = None,
    ) -> None:
        reasons = {
            200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 431: "Request Header Fields Too Large",
        }
        headers = [
            f"HTTP/1.1 {status} {reasons[status]}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body) if content_length is None else content_length}",
            "Cache-Control: no-store",
            "Content-Security-Policy: default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; form-action 'self'",
            "Referrer-Policy: no-referrer",
            "X-Content-Type-Options: nosniff",
            "Connection: close",
            "",
            "",
        ]
        writer.write("\r\n".join(headers).encode("ascii") + body)
        await writer.drain()
