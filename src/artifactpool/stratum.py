"""Minimal asynchronous Stratum V1 server for historical artifact replay."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import logging
import math
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence

from .replay import DIFFICULTY_ONE_TARGET, ReplayArtifact, ShareResult


LOGGER = logging.getLogger("artifactpool.stratum")
MAX_MESSAGE_SIZE = 1024 * 1024
# ESP-Miner stores the wire ID in a 32-byte buffer including the terminator.
MAX_JOB_ID_BYTES = 31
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
    run_id: str
    catalog_pass: int

    @property
    def tracking_id(self) -> str:
        return f"{self.run_id}:{self.job_id}"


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
    if len(decoded) != byte_length:
        raise StratumRequestError(-32602, f"{field} is malformed hex")
    return value.lower(), decoded


def _uint32_hex(value: Any, field: str) -> int:
    _, decoded = _fixed_hex(value, field, byte_length=4)
    return int.from_bytes(decoded, "big")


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
        if not math.isfinite(rotation_seconds) or rotation_seconds < 0:
            raise ValueError("rotation seconds must be finite and nonnegative")
        artifacts = (
            [artifact]
            if isinstance(artifact, ReplayArtifact)
            else list(artifact)
        )
        self.verify_catalog(artifacts, difficulty)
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
        self.duplicate_shares = 0
        self.rediscoveries = 0
        self._next_session_id = 1
        self._artifact_index = 0
        self._job_sequence = 0
        self._run_id = secrets.token_hex(8)
        self._jobs: dict[str, ReplayJob] = {}
        self.current_job = self._make_job(self.artifacts[0]) if self.artifacts else None
        self._sessions: set[StratumSession] = set()
        self._listener: asyncio.AbstractServer | None = None
        self._rotation_task: asyncio.Task[None] | None = None
        self._rotation_lock = asyncio.Lock()
        self._job_served_event: asyncio.Event | None = None
        self._rotation_wakeup_event: asyncio.Event | None = None
        self._catalog_complete_event: asyncio.Event | None = None
        self._job_served_at: float | None = None
        self._job_served_at_utc: str | None = None

    @staticmethod
    def verify_catalog(artifacts: Sequence[ReplayArtifact], difficulty: int) -> None:
        if not artifacts:
            return
        first_identity = (artifacts[0].extranonce1, artifacts[0].extranonce2_size)
        share_target = DIFFICULTY_ONE_TARGET // difficulty
        for candidate in artifacts:
            if (candidate.extranonce1, candidate.extranonce2_size) != first_identity:
                raise ValueError(
                    "all catalog artifacts must share extranonce1 and extranonce2 size"
                )
            if int(candidate.block_hash, 16) > share_target:
                raise ValueError(
                    "configured share difficulty is higher than an artifact's "
                    "winning hash difficulty"
                )

    async def replace_catalog(
        self,
        artifacts: Sequence[ReplayArtifact],
        *,
        rotation_seconds: float,
        advance_on_rediscovery: bool,
        version_mask: int,
        version_bits_mode: str,
        persist: Callable[[], None],
    ) -> None:
        """Activate a verified catalog and renegotiate jobs on miner reconnect."""
        async with self._rotation_lock:
            persist()
            previous_task = self._rotation_task
            if previous_task is not None:
                previous_task.cancel()
            for session in self._sessions:
                session.writer.close()
            self.artifacts = tuple(artifacts)
            self.rotation_seconds = rotation_seconds
            self.advance_on_rediscovery = advance_on_rediscovery
            self.version_mask = version_mask
            self.version_bits_mode = version_bits_mode
            self._run_id = secrets.token_hex(8)
            self._artifact_index = 0
            self._job_sequence = 0
            self._jobs.clear()
            self._job_served_event.clear()
            self._rotation_wakeup_event.clear()
            self._job_served_at = None
            self._job_served_at_utc = None
            self.current_job = self._make_job(self.artifacts[0]) if self.artifacts else None
            self._rotation_task = (
                asyncio.create_task(self._rotation_loop()) if rotation_seconds > 0 else None
            )
            if previous_task is not None:
                await asyncio.gather(previous_task, return_exceptions=True)

    @property
    def artifact(self) -> ReplayArtifact | None:
        return self.current_job.artifact if self.current_job else None

    def _make_job(self, artifact: ReplayArtifact) -> ReplayJob:
        self._job_sequence += 1
        job_id = artifact.job_id
        if len(self.artifacts) > 1 or self.rotation_seconds or len(job_id) > MAX_JOB_ID_BYTES:
            job_id = secrets.token_hex(12)
        job = ReplayJob(
            job_id=job_id,
            artifact=artifact,
            run_id=self._run_id,
            catalog_pass=(self._job_sequence - 1) // len(self.artifacts) + 1,
        )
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
        self._listener = listener
        if self.rotation_seconds > 0:
            self._rotation_task = asyncio.create_task(self._rotation_loop())
        return listener

    async def stop(self) -> None:
        if self._listener is not None:
            self._listener.close()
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
            except ConnectionError:
                pass
        if self._listener is not None:
            await self._listener.wait_closed()
            self._listener = None

    async def _rotation_loop(self) -> None:
        while True:
            if self._job_served_event is None:
                raise RuntimeError("server has not been started")
            await self._job_served_event.wait()
            job = self.current_job
            served_at = self._job_served_at
            if job is None or served_at is None:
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
            await self.rotate(expected_job_id=job.job_id)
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
        if job is self.current_job and self._job_served_event is not None:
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
            if session.writer.is_closing():
                continue
            sessions.append(
                {
                    "session_id": session.session_id,
                    "worker": session.worker,
                    "peer": session.peer,
                    "connected_at": session.connected_at,
                    "subscribed": session.subscribed,
                    "authorized": session.authorized,
                    "job_id": session.current_job_id,
                    "user_agent": session.user_agent,
                    "last_share_at": session.last_share_at,
                    "accepted_shares": session.accepted_shares,
                    "rejected_shares": session.rejected_shares,
                    "duplicate_shares": session.duplicate_shares,
                    "rediscoveries": session.rediscoveries,
                    "version_mask": f"{self.version_mask:08x}" if session.version_rolling_negotiated else None,
                }
            )
        job = self.current_job
        mode = "empty"
        if job is not None:
            mode = "single" if self.rotation_seconds == 0 else "loop" if self.loop_catalog else "once"
        return {
            "catalog_index": self._artifact_index if job else None,
            "catalog_total": len(self.artifacts),
            "catalog_mode": mode,
            "run_id": self._run_id,
            "pass": job.catalog_pass if job else None,
            "job_id": job.job_id if job else None,
            "job_served_at": self._job_served_at_utc,
            "job_elapsed_seconds": elapsed,
            "rotation_seconds": self.rotation_seconds,
            "difficulty": self.difficulty,
            "accepted_shares": self.accepted_shares,
            "rejected_shares": self.rejected_shares,
            "duplicate_shares": self.duplicate_shares,
            "rediscoveries": self.rediscoveries,
            "sessions": sessions,
        }

    async def rotate(self, *, expected_job_id: str | None = None) -> None:
        async with self._rotation_lock:
            job = self.current_job
            if job is None or (expected_job_id is not None and job.job_id != expected_job_id):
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
            connected = []
            for session in self._sessions:
                session.share_outcomes = {
                    key: reason for key, reason in session.share_outcomes.items()
                    if key[0] in self._jobs
                }
                if session.job_sent and not session.writer.is_closing():
                    connected.append(session.send_job(self.current_job))
            if connected:
                await asyncio.gather(*connected)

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
        session.last_share_at = datetime.now(timezone.utc).isoformat()
        if result.accepted:
            self.accepted_shares += 1
            session.accepted_shares += 1
        else:
            self.rejected_shares += 1
            session.rejected_shares += 1
        if result.artifact_rediscovered:
            session.rediscoveries += 1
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
            if result.artifact_rediscovered:
                self.tracker.record_discovery(
                    worker=submission.worker,
                    block_hash=job.artifact.block_hash,
                    height=job.artifact.height,
                    nonce=submission.nonce,
                    extranonce2=submission.extranonce2_hex,
                    job_id=job.tracking_id,
                    run_id=job.run_id,
                    catalog_pass=job.catalog_pass,
                    count_as_share=True,
                )
            else:
                self.tracker.record_share(worker=submission.worker, accepted=result.accepted)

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
        self.run_id = server._run_id
        self.session_id = session_id
        self.reader = reader
        self.writer = writer
        self.subscribed = False
        self.authorized = False
        self.job_sent = False
        self.version_rolling_negotiated = False
        self.worker: str | None = None
        self.user_agent: str | None = None
        self.last_share_at: str | None = None
        self.accepted_shares = 0
        self.rejected_shares = 0
        self.duplicate_shares = 0
        self.rediscoveries = 0
        self.issued_jobs: set[str] = set()
        self._job_lock = asyncio.Lock()
        self.connected_at = datetime.now(timezone.utc).isoformat()
        self.current_job_id: str | None = None
        # The cached rejection reason is None for a valid share.
        self.share_outcomes: dict[tuple[str, str, int, int, int], str | None] = {}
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
                if params and isinstance(params[0], str):
                    self.user_agent = params[0][:200]
                if not self.server.artifacts:
                    raise StratumRequestError(-32000, "Pool is waiting for a replay catalog")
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
        if self.worker is not None and self.worker != params[0]:
            raise StratumRequestError(-32602, "reconnect to change worker name")
        self.worker = params[0]
        self.authorized = True

    async def _maybe_send_job(self) -> None:
        if not self.subscribed or not self.authorized or self.job_sent:
            return
        await self._send_notification(
            "mining.set_difficulty", [self.server.difficulty]
        )
        while not self.job_sent and not self.writer.is_closing():
            job = self.server.current_job
            if job is None:
                return
            await self.send_job(job)

    async def send_job(self, job: ReplayJob) -> None:
        async with self._job_lock:
            if job is not self.server.current_job or self.current_job_id == job.job_id:
                return
            try:
                await self._send_job(job)
            except ConnectionError:
                self.writer.close()

    async def _send_job(self, job: ReplayJob) -> None:
        params = job.artifact.notify_params(
            clean_jobs=True,
            version_mask=self.server.version_mask,
            version_bits_mode=self.server.version_bits_mode,
            job_id=job.job_id,
        )
        # Register the job before yielding to a miner submitting a share.
        await self._send({"id": None, "method": "mining.notify", "params": params}, drain=False)
        self.job_sent = True
        self.current_job_id = job.job_id
        self.issued_jobs.intersection_update(self.server._jobs)
        self.issued_jobs.add(job.job_id)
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
                job_id=job.tracking_id,
                block_hash=job.artifact.block_hash,
                height=job.artifact.height,
                run_id=job.run_id,
                catalog_pass=job.catalog_pass,
            )
        await self._drain()

    async def _submit(self, request_id: Any, params: list[Any]) -> None:
        if not self.subscribed or not self.authorized:
            raise StratumRequestError(-32000, "miner is not subscribed and authorized")
        if len(params) not in (5, 6):
            raise StratumRequestError(-32602, "mining.submit requires 5 or 6 parameters")
        worker, job_id, extranonce2_value, ntime_value, nonce_value = params[:5]
        if not isinstance(worker, str) or not worker:
            raise StratumRequestError(-32602, "worker name is required")
        if worker != self.worker:
            raise StratumRequestError(-32602, "worker does not match the authorized name")
        if not isinstance(job_id, str):
            raise StratumRequestError(-32602, "job ID must be a string")
        job = self.server._jobs.get(job_id)
        if job is None or job.run_id != self.run_id or job_id not in self.issued_jobs:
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
        if submission_key in self.share_outcomes:
            reason = self.share_outcomes[submission_key]
            self.last_share_at = datetime.now(timezone.utc).isoformat()
            self.server.duplicate_shares += 1
            self.duplicate_shares += 1
            if self.server.tracker is not None:
                self.server.tracker.record_duplicate(worker=worker)
            await self._acknowledge_share(request_id, reason)
            return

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
            reason = str(error)
            self.share_outcomes[submission_key] = reason
            self.last_share_at = datetime.now(timezone.utc).isoformat()
            self.server.rejected_shares += 1
            self.rejected_shares += 1
            LOGGER.info(
                "share rejected worker=%s reason=%s en2=%s nonce=%08x version_bits=%08x",
                worker,
                reason,
                extranonce2_hex,
                nonce,
                version_bits,
            )
            if self.server.tracker is not None:
                self.server.tracker.record_share(worker=worker, accepted=False)
            await self._send_rejection(request_id, reason)
            return

        reason = None if result.accepted else result.reason or "Rejected share"
        self.share_outcomes[submission_key] = reason
        submission = Submission(
            worker=worker,
            job_id=job_id,
            extranonce2_hex=extranonce2_hex,
            ntime=ntime,
            nonce=nonce,
            version_bits=version_bits,
        )
        await self.server.record_share(self, submission, result, job)
        await self._acknowledge_share(request_id, reason)
        if result.artifact_rediscovered and self.server.advance_on_rediscovery:
            await self.server.rotate(expected_job_id=job.job_id)

    async def _acknowledge_share(self, request_id: Any, reason: str | None) -> None:
        if reason is None:
            await self._send_result(request_id, True)
        else:
            await self._send_rejection(request_id, reason)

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

    async def _send(self, message: dict[str, Any], *, drain: bool = True) -> None:
        payload = json.dumps(message, separators=(",", ":")) + "\n"
        async with self._send_lock:
            if self.writer.is_closing():
                raise ConnectionError("miner disconnected")
            self.writer.write(payload.encode("utf-8"))
            if drain:
                await self._drain()

    async def _drain(self) -> None:
        try:
            await asyncio.wait_for(self.writer.drain(), timeout=5)
        except asyncio.TimeoutError as error:
            self.writer.close()
            raise ConnectionError("miner write timed out") from error
