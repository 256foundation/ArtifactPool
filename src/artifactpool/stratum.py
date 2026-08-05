"""Minimal asynchronous Stratum V1 server for historical artifact replay."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence

from .replay import ReplayArtifact, ShareResult


LOGGER = logging.getLogger("artifactpool.stratum")
MAX_MESSAGE_SIZE = 1024 * 1024
BIP320_VERSION_ROLLING_MASK = 0x1FFFE000


class StratumRequestError(ValueError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Submission:
    worker: str
    job_id: str
    extranonce2_hex: str
    ntime: int
    nonce: int
    version_bits: int


@dataclass(frozen=True)
class ReplayJob:
    job_id: str
    artifact: ReplayArtifact
    sequence: int


ShareCallback = Callable[
    ["StratumSession", Submission, ShareResult],
    Optional[Awaitable[None]],
]


def _fixed_hex(value: Any, field: str, *, byte_length: int) -> tuple[str, bytes]:
    if not isinstance(value, str):
        raise StratumRequestError(-32602, f"{field} must be a hex string")
    if len(value) != byte_length * 2:
        raise StratumRequestError(
            -32602, f"{field} must be exactly {byte_length} bytes"
        )
    try:
        decoded = bytes.fromhex(value)
    except ValueError as error:
        raise StratumRequestError(-32602, f"{field} is malformed hex") from error
    return value.lower(), decoded


def _uint32_hex(value: Any, field: str) -> int:
    text, decoded = _fixed_hex(value, field, byte_length=4)
    del decoded
    return int(text, 16)


class StratumServer:
    def __init__(
        self,
        artifact: ReplayArtifact | Sequence[ReplayArtifact],
        *,
        difficulty: int = 256,
        version_mask: int = 0,
        version_bits_mode: str = "bip310",
        rotation_seconds: float = 0,
        advance_on_rediscovery: bool = False,
        loop_catalog: bool = True,
        tracker: Any | None = None,
        on_share: ShareCallback | None = None,
    ):
        if difficulty <= 0:
            raise ValueError("difficulty must be positive")
        if not 0 <= version_mask <= 0xFFFFFFFF:
            raise ValueError("version mask must be a uint32")
        if version_mask & ~BIP320_VERSION_ROLLING_MASK:
            raise ValueError("version mask contains bits outside the BIP320 field")
        if version_bits_mode not in {"bip310", "bitaxe"}:
            raise ValueError("unsupported version-bits mode")
        if rotation_seconds < 0:
            raise ValueError("rotation seconds cannot be negative")
        artifacts = (
            [artifact]
            if isinstance(artifact, ReplayArtifact)
            else list(artifact)
        )
        if not artifacts:
            raise ValueError("at least one artifact is required")
        first_identity = (artifacts[0].extranonce1, artifacts[0].extranonce2_size)
        for candidate in artifacts:
            if (candidate.extranonce1, candidate.extranonce2_size) != first_identity:
                raise ValueError(
                    "all catalog artifacts must share extranonce1 and extranonce2 size"
                )
            winning_version_bits = (
                candidate.version & version_mask
                if version_bits_mode == "bip310"
                else 0
            )
            known_result = candidate.validate_share(
                extranonce2=candidate.winning_extranonce2,
                ntime=candidate.ntime,
                nonce=candidate.winning_nonce,
                version_bits=winning_version_bits,
                version_mask=version_mask,
                share_difficulty=difficulty,
                version_bits_mode=version_bits_mode,
            )
            if not known_result.accepted:
                raise ValueError(
                    "configured share difficulty is higher than an artifact's "
                    "winning hash difficulty"
                )
        self.artifacts = tuple(artifacts)
        self.difficulty = difficulty
        self.version_mask = version_mask
        self.version_bits_mode = version_bits_mode
        self.rotation_seconds = rotation_seconds
        self.advance_on_rediscovery = advance_on_rediscovery
        self.loop_catalog = loop_catalog
        self.tracker = tracker
        self.on_share = on_share
        self.connections = 0
        self.accepted_shares = 0
        self.rejected_shares = 0
        self.rediscoveries = 0
        self._next_session_id = 1
        self._artifact_index = 0
        self._job_sequence = 0
        self._run_id = secrets.token_hex(4)
        self._jobs: dict[str, ReplayJob] = {}
        self.current_job = self._make_job(self.artifacts[0])
        self._sessions: set[StratumSession] = set()
        self._rotation_task: asyncio.Task[None] | None = None
        self._rotation_lock: asyncio.Lock | None = None
        self._job_served_event: asyncio.Event | None = None
        self._rotation_wakeup_event: asyncio.Event | None = None
        self._catalog_complete_event: asyncio.Event | None = None
        self._job_served_at: float | None = None
        self._job_served_at_utc: str | None = None

    @property
    def artifact(self) -> ReplayArtifact:
        return self.current_job.artifact

    def _make_job(self, artifact: ReplayArtifact) -> ReplayJob:
        self._job_sequence += 1
        if len(self.artifacts) == 1 and self.rotation_seconds == 0:
            job_id = artifact.job_id
        else:
            job_id = (
                f"{artifact.job_id}-{self._run_id}-{self._job_sequence:08x}"
            )
        job = ReplayJob(job_id=job_id, artifact=artifact, sequence=self._job_sequence)
        self._jobs[job_id] = job
        while len(self._jobs) > 64:
            del self._jobs[next(iter(self._jobs))]
        return job

    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        self._job_served_event = asyncio.Event()
        self._rotation_wakeup_event = asyncio.Event()
        self._catalog_complete_event = asyncio.Event()
        listener = await asyncio.start_server(
            self._accept,
            host,
            port,
            limit=MAX_MESSAGE_SIZE,
        )
        if self.rotation_seconds > 0:
            self._rotation_task = asyncio.create_task(self._rotation_loop())
        return listener

    async def stop(self) -> None:
        if self._rotation_task is not None:
            self._rotation_task.cancel()
            try:
                await self._rotation_task
            except asyncio.CancelledError:
                pass
            self._rotation_task = None
        for session in list(self._sessions):
            session.writer.close()
        for session in list(self._sessions):
            try:
                await session.writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _rotation_loop(self) -> None:
        while True:
            if self._job_served_event is None:
                raise RuntimeError("server has not been started")
            await self._job_served_event.wait()
            expected_job_id = self.current_job.job_id
            served_at = self._job_served_at
            if served_at is None:
                continue
            remaining = max(0.0, self.rotation_seconds - (time.monotonic() - served_at))
            if self._rotation_wakeup_event is None:
                raise RuntimeError("server has not been started")
            self._rotation_wakeup_event.clear()
            try:
                await asyncio.wait_for(
                    self._rotation_wakeup_event.wait(), timeout=remaining
                )
                continue
            except asyncio.TimeoutError:
                pass
            await self.rotate(expected_job_id=expected_job_id)
            if (
                self._catalog_complete_event is not None
                and self._catalog_complete_event.is_set()
            ):
                return

    async def wait_catalog_complete(self) -> None:
        if self._catalog_complete_event is None:
            raise RuntimeError("server has not been started")
        await self._catalog_complete_event.wait()

    def mark_job_served(self, job: ReplayJob) -> None:
        if job.job_id == self.current_job.job_id and self._job_served_event is not None:
            if not self._job_served_event.is_set():
                self._job_served_at = time.monotonic()
                self._job_served_at_utc = datetime.now(timezone.utc).isoformat()
            self._job_served_event.set()
            if self._rotation_wakeup_event is not None:
                self._rotation_wakeup_event.set()

    def runtime_status(self) -> dict[str, Any]:
        elapsed = (
            max(0.0, time.monotonic() - self._job_served_at)
            if self._job_served_at is not None
            else None
        )
        sessions = []
        for session in sorted(self._sessions, key=lambda item: item.session_id):
            sessions.append(
                {
                    "session_id": session.session_id,
                    "worker": session.worker,
                    "peer": session.peer,
                    "connected_at": session.connected_at,
                    "subscribed": session.subscribed,
                    "authorized": session.authorized,
                    "job_id": session.current_job_id,
                }
            )
        return {
            "catalog_index": self._artifact_index,
            "catalog_total": len(self.artifacts),
            "catalog_mode": "loop" if self.loop_catalog else "once",
            "run_id": self._run_id,
            "pass": (self.current_job.sequence - 1) // len(self.artifacts) + 1,
            "job_id": self.current_job.job_id,
            "job_served_at": self._job_served_at_utc,
            "job_elapsed_seconds": elapsed,
            "rotation_seconds": self.rotation_seconds,
            "difficulty": self.difficulty,
            "accepted_shares": self.accepted_shares,
            "rejected_shares": self.rejected_shares,
            "rediscoveries": self.rediscoveries,
            "sessions": sessions,
        }

    async def rotate(self, *, expected_job_id: str | None = None) -> None:
        if self._rotation_lock is None:
            self._rotation_lock = asyncio.Lock()
        async with self._rotation_lock:
            if expected_job_id is not None and self.current_job.job_id != expected_job_id:
                return
            if self._job_served_event is None or not self._job_served_event.is_set():
                return
            if self._artifact_index == len(self.artifacts) - 1:
                if not self.loop_catalog:
                    if self._catalog_complete_event is not None:
                        self._catalog_complete_event.set()
                    return
                self._artifact_index = 0
            else:
                self._artifact_index += 1
            self._job_served_event.clear()
            self._job_served_at = None
            self._job_served_at_utc = None
            self.current_job = self._make_job(self.artifacts[self._artifact_index])
            for session in list(self._sessions):
                session.seen_submissions = {
                    item for item in session.seen_submissions if item[0] in self._jobs
                }
                if session.subscribed and session.authorized:
                    try:
                        await session.send_job(self.current_job)
                    except (ConnectionError, BrokenPipeError):
                        pass

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session_id = self._next_session_id
        self._next_session_id += 1
        session = StratumSession(
            server=self,
            session_id=session_id,
            reader=reader,
            writer=writer,
        )
        self.connections += 1
        self._sessions.add(session)
        try:
            await session.run()
        finally:
            self._sessions.discard(session)
            self.connections -= 1

    async def record_share(
        self,
        session: "StratumSession",
        submission: Submission,
        result: ShareResult,
        job: ReplayJob,
    ) -> None:
        if result.accepted:
            self.accepted_shares += 1
        else:
            self.rejected_shares += 1
        if result.artifact_rediscovered:
            self.rediscoveries += 1
            LOGGER.warning(
                "ARTIFACT REDISCOVERED height=%s hash=%s worker=%s nonce=%08x extranonce2=%s",
                job.artifact.height,
                result.hash,
                submission.worker,
                submission.nonce,
                submission.extranonce2_hex,
            )
        elif result.accepted:
            LOGGER.info(
                "share accepted worker=%s diff=%s hash=%s en2=%s nonce=%08x",
                submission.worker,
                result.difficulty,
                result.hash,
                submission.extranonce2_hex,
                submission.nonce,
            )
        else:
            LOGGER.info(
                "share rejected worker=%s reason=%s diff=%s en2=%s nonce=%08x",
                submission.worker,
                result.reason,
                result.difficulty,
                submission.extranonce2_hex,
                submission.nonce,
            )

        if self.tracker is not None:
            self.tracker.record_share(worker=submission.worker, accepted=result.accepted)
            if result.artifact_rediscovered:
                self.tracker.record_discovery(
                    worker=submission.worker,
                    block_hash=job.artifact.block_hash,
                    height=job.artifact.height,
                    nonce=submission.nonce,
                    extranonce2=submission.extranonce2_hex,
                    job_id=job.job_id,
                    run_id=self._run_id,
                    catalog_pass=(job.sequence - 1) // len(self.artifacts) + 1,
                )

        if self.on_share is not None:
            callback_result = self.on_share(session, submission, result)
            if inspect.isawaitable(callback_result):
                await callback_result


class StratumSession:
    def __init__(
        self,
        *,
        server: StratumServer,
        session_id: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ):
        self.server = server
        self.session_id = session_id
        self.reader = reader
        self.writer = writer
        self.subscribed = False
        self.authorized = False
        self.job_sent = False
        self.version_rolling_negotiated = False
        self.worker: str | None = None
        self.connected_at = datetime.now(timezone.utc).isoformat()
        self.current_job_id: str | None = None
        self.seen_submissions: set[tuple[str, str, int, int, int]] = set()
        self._send_lock = asyncio.Lock()
        peer = writer.get_extra_info("peername")
        self.peer = str(peer) if peer is not None else "unknown"

    async def run(self) -> None:
        LOGGER.info("miner connected session=%s peer=%s", self.session_id, self.peer)
        try:
            while True:
                try:
                    line = await self.reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    await self._send_error(None, -32600, "request exceeds size limit")
                    break
                if not line:
                    break
                if len(line) > MAX_MESSAGE_SIZE:
                    await self._send_error(None, -32600, "request exceeds size limit")
                    break
                await self._process_line(line)
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            LOGGER.info(
                "miner disconnected session=%s peer=%s worker=%s",
                self.session_id,
                self.peer,
                self.worker,
            )
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _process_line(self, line: bytes) -> None:
        try:
            request = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            await self._send_error(None, -32700, "parse error")
            return
        if not isinstance(request, dict):
            await self._send_error(None, -32600, "request must be an object")
            return
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", [])
        if not isinstance(method, str):
            await self._send_error(request_id, -32600, "method must be a string")
            return
        if not isinstance(params, list):
            await self._send_error(request_id, -32602, "params must be an array")
            return

        try:
            if method == "mining.configure":
                result = self._configure(params)
                await self._send_result(request_id, result)
            elif method == "mining.subscribe":
                self.subscribed = True
                subscription_id = f"artifactpool-{self.session_id:08x}"
                result = [
                    [
                        ["mining.set_difficulty", subscription_id],
                        ["mining.notify", subscription_id],
                    ],
                    self.server.artifacts[0].extranonce1.hex(),
                    self.server.artifacts[0].extranonce2_size,
                ]
                await self._send_result(request_id, result)
                await self._maybe_send_job()
            elif method == "mining.authorize":
                self._authorize(params)
                await self._send_result(request_id, True)
                await self._maybe_send_job()
            elif method in {
                "mining.extranonce.subscribe",
                "mining.suggest_difficulty",
                "mining.ping",
            }:
                await self._send_result(request_id, True)
            elif method == "mining.submit":
                await self._submit(request_id, params)
            else:
                await self._send_error(request_id, -32601, f"unknown method {method}")
        except StratumRequestError as error:
            await self._send_error(request_id, error.code, error.message)

    def _configure(self, params: list[Any]) -> dict[str, Any]:
        if not params or not isinstance(params[0], list):
            raise StratumRequestError(-32602, "mining.configure extensions are required")
        requested = params[0]
        if not all(isinstance(item, str) for item in requested):
            raise StratumRequestError(-32602, "extension names must be strings")
        result: dict[str, Any] = {}
        for extension in requested:
            if extension == "version-rolling":
                self.version_rolling_negotiated = True
                result[extension] = True
                result["version-rolling.mask"] = (
                    f"{self.server.version_mask:08x}"
                )
            elif extension == "subscribe-extranonce":
                result[extension] = True
            else:
                result[extension] = False
        return result

    def _authorize(self, params: list[Any]) -> None:
        if not params or not isinstance(params[0], str) or not params[0]:
            raise StratumRequestError(-32602, "worker name is required")
        self.worker = params[0]
        self.authorized = True

    async def _maybe_send_job(self) -> None:
        if not self.subscribed or not self.authorized or self.job_sent:
            return
        await self._send_notification(
            "mining.set_difficulty", [self.server.difficulty]
        )
        await self.send_job(self.server.current_job)

    async def send_job(self, job: ReplayJob) -> None:
        await self._send_notification(
            "mining.notify",
            job.artifact.notify_params(
                clean_jobs=True,
                version_mask=self.server.version_mask,
                version_bits_mode=self.server.version_bits_mode,
                job_id=job.job_id,
            ),
        )
        self.job_sent = True
        self.current_job_id = job.job_id
        self.server.mark_job_served(job)
        LOGGER.info(
            "job sent session=%s worker=%s job=%s height=%s difficulty=%s",
            self.session_id,
            self.worker,
            job.job_id,
            job.artifact.height,
            self.server.difficulty,
        )
        if self.server.tracker is not None and self.worker is not None:
            self.server.tracker.record_attempt(
                worker=self.worker,
                job_id=job.job_id,
                block_hash=job.artifact.block_hash,
                height=job.artifact.height,
                run_id=self.server._run_id,
                catalog_pass=(job.sequence - 1) // len(self.server.artifacts) + 1,
            )

    async def _submit(self, request_id: Any, params: list[Any]) -> None:
        if not self.subscribed or not self.authorized:
            raise StratumRequestError(-32000, "miner is not subscribed and authorized")
        if len(params) not in (5, 6):
            raise StratumRequestError(-32602, "mining.submit requires 5 or 6 parameters")
        worker, job_id, extranonce2_value, ntime_value, nonce_value = params[:5]
        if not isinstance(worker, str) or not worker:
            raise StratumRequestError(-32602, "worker name is required")
        job = self.server._jobs.get(job_id)
        if job is None:
            await self._send_rejection(request_id, "Job not found")
            return

        extranonce2_hex, extranonce2 = _fixed_hex(
            extranonce2_value,
            "extranonce2",
            byte_length=job.artifact.extranonce2_size,
        )
        ntime = _uint32_hex(ntime_value, "ntime")
        nonce = _uint32_hex(nonce_value, "nonce")
        version_bits = (
            _uint32_hex(params[5], "version_bits") if len(params) == 6 else 0
        )

        submission_key = (
            job_id,
            extranonce2_hex,
            ntime,
            nonce,
            version_bits,
        )
        if submission_key in self.seen_submissions:
            if self.server.tracker is not None:
                self.server.tracker.record_duplicate(worker=worker)
            await self._send_rejection(request_id, "Duplicate share")
            return
        self.seen_submissions.add(submission_key)

        try:
            result = job.artifact.validate_share(
                extranonce2=extranonce2,
                ntime=ntime,
                nonce=nonce,
                version_bits=version_bits,
                version_mask=self.server.version_mask,
                share_difficulty=self.server.difficulty,
                version_bits_mode=self.server.version_bits_mode,
            )
        except ValueError as error:
            await self._send_rejection(request_id, str(error))
            return

        submission = Submission(
            worker=worker,
            job_id=job_id,
            extranonce2_hex=extranonce2_hex,
            ntime=ntime,
            nonce=nonce,
            version_bits=version_bits,
        )
        await self.server.record_share(self, submission, result, job)
        if result.accepted:
            await self._send_result(request_id, True)
        else:
            await self._send_rejection(request_id, result.reason or "Rejected share")
        if result.artifact_rediscovered and self.server.advance_on_rediscovery:
            await self.server.rotate(expected_job_id=job.job_id)

    async def _send_result(self, request_id: Any, result: Any) -> None:
        await self._send({"id": request_id, "result": result, "error": None})

    async def _send_error(self, request_id: Any, code: int, message: str) -> None:
        await self._send(
            {"id": request_id, "result": None, "error": [code, message, None]}
        )

    async def _send_rejection(self, request_id: Any, reason: str) -> None:
        await self._send(
            {
                "id": request_id,
                "result": False,
                "error": None,
                "reject-reason": reason,
            }
        )

    async def _send_notification(self, method: str, params: list[Any]) -> None:
        await self._send({"id": None, "method": method, "params": params})

    async def _send(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message, separators=(",", ":")) + "\n"
        async with self._send_lock:
            self.writer.write(payload.encode("utf-8"))
            await self.writer.drain()
