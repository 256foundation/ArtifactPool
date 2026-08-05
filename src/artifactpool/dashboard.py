"""Dependency-free HTTP dashboard for live artifactPool state."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from .bitcoin import (
    decimal_string,
    difficulty_for_hash,
    difficulty_for_target,
    parse_transaction_bytes,
    sha256d,
)
from .replay import ReplayArtifact
from .stratum import StratumServer
from .tracking import ArtifactTracker


MAX_REQUEST_SIZE = 16 * 1024
WEB_ROOT = Path(__file__).with_name("web")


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
    ):
        self.server = server
        self.artifacts = artifacts
        self.tracker = tracker

    def snapshot(self) -> dict[str, Any]:
        runtime = self.server.runtime_status()
        hashes = {artifact.block_hash for artifact in self.artifacts}
        outcomes = (
            self.tracker.artifact_outcomes(
                hashes, run_id=runtime["run_id"], catalog_pass=runtime["pass"]
            )
            if self.tracker
            else {}
        )
        active_workers = {
            session["worker"]
            for session in runtime["sessions"]
            if session["worker"] and session["authorized"] and session["subscribed"]
        }
        worker_names = sorted(set(outcomes) | active_workers)
        workers = []
        for worker in worker_names:
            worker_outcomes = outcomes.get(worker, {})
            sessions = [item for item in runtime["sessions"] if item["worker"] == worker]
            found = sum(1 for item in worker_outcomes.values() if item.get("current_found"))
            tested = sum(1 for item in worker_outcomes.values() if item.get("current_attempted"))
            current = 1 if sessions and worker_outcomes.get(
                self.artifacts[runtime["catalog_index"]].block_hash, {}
            ).get("current_attempted") else 0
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
                    "total": len(self.artifacts),
                    "completion_percent": round(tested * 100 / len(self.artifacts), 1),
                }
            )
        artifacts = []
        for index, artifact in enumerate(self.artifacts):
            item_outcomes = {}
            for worker in worker_names:
                outcome = outcomes.get(worker, {}).get(artifact.block_hash, {})
                is_current = worker in active_workers and index == runtime["catalog_index"]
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
            "current_block": artifact_block_details(
                self.artifacts[runtime["catalog_index"]]
            ),
            "workers": workers,
            "artifacts": artifacts,
        }


class DashboardServer:
    def __init__(self, state: DashboardState):
        self.state = state
        self.listener: asyncio.AbstractServer | None = None

    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        self.listener = await asyncio.start_server(
            self._handle, host, port, limit=MAX_REQUEST_SIZE
        )
        return self.listener

    async def stop(self) -> None:
        if self.listener is not None:
            self.listener.close()
            await self.listener.wait_closed()
            self.listener = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            if len(request) > MAX_REQUEST_SIZE:
                await self._respond(writer, 431, b"Request too large", "text/plain")
                return
            line = request.split(b"\r\n", 1)[0].decode("ascii")
            method, target, _version = line.split(" ", 2)
            path = urlsplit(target).path
            if method not in {"GET", "HEAD"}:
                await self._respond(writer, 405, b"Method not allowed", "text/plain")
                return
            if path == "/api/status":
                body = json.dumps(self.state.snapshot(), separators=(",", ":")).encode()
                content_type = "application/json; charset=utf-8"
            else:
                assets = {
                    "/": ("index.html", "text/html; charset=utf-8"),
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
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            await self._respond(writer, 400, b"Bad request", "text/plain")
        except (ConnectionError, BrokenPipeError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str,
        *,
        content_length: int | None = None,
    ) -> None:
        reasons = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed", 431: "Request Header Fields Too Large"}
        headers = [
            f"HTTP/1.1 {status} {reasons[status]}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body) if content_length is None else content_length}",
            "Cache-Control: no-store",
            "Content-Security-Policy: default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self'",
            "Referrer-Policy: no-referrer",
            "X-Content-Type-Options: nosniff",
            "Connection: close",
            "",
            "",
        ]
        writer.write("\r\n".join(headers).encode("ascii") + body)
        await writer.drain()
