"""Persistent SQLite tracking for artifact attempts and rediscoveries."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ArtifactTracker:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS attempts (
                worker TEXT NOT NULL,
                job_id TEXT NOT NULL,
                block_hash TEXT NOT NULL,
                height INTEGER,
                sent_at TEXT NOT NULL,
                PRIMARY KEY (worker, job_id)
            );
            CREATE TABLE IF NOT EXISTS discoveries (
                worker TEXT NOT NULL,
                block_hash TEXT NOT NULL,
                height INTEGER,
                first_found_at TEXT NOT NULL,
                last_found_at TEXT NOT NULL,
                find_count INTEGER NOT NULL,
                nonce TEXT NOT NULL,
                extranonce2 TEXT NOT NULL,
                PRIMARY KEY (worker, block_hash)
            );
            CREATE TABLE IF NOT EXISTS worker_counters (
                worker TEXT PRIMARY KEY,
                accepted_shares INTEGER NOT NULL DEFAULT 0,
                rejected_shares INTEGER NOT NULL DEFAULT 0,
                duplicate_shares INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        attempt_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")
        }
        if "run_id" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN run_id TEXT")
        if "catalog_pass" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN catalog_pass INTEGER")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS discovery_events (
                worker TEXT NOT NULL, job_id TEXT NOT NULL, block_hash TEXT NOT NULL,
                run_id TEXT NOT NULL, catalog_pass INTEGER NOT NULL,
                found_at TEXT NOT NULL, nonce TEXT NOT NULL, extranonce2 TEXT NOT NULL,
                PRIMARY KEY (worker, job_id, block_hash)
            );
            CREATE INDEX IF NOT EXISTS idx_attempts_run_pass_worker
                ON attempts(run_id, catalog_pass, worker);
            CREATE INDEX IF NOT EXISTS idx_discovery_events_run_pass_worker
                ON discovery_events(run_id, catalog_pass, worker);
            PRAGMA optimize;
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def record_attempt(
        self,
        *,
        worker: str,
        job_id: str,
        block_hash: str,
        height: int | None,
        run_id: str | None = None,
        catalog_pass: int | None = None,
    ) -> None:
        self.connection.execute(
            """INSERT OR IGNORE INTO attempts(
                worker, job_id, block_hash, height, sent_at, run_id, catalog_pass
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (worker, job_id, block_hash, height, _now(), run_id, catalog_pass),
        )
        self.connection.commit()

    def record_share(self, *, worker: str, accepted: bool) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO worker_counters(worker) VALUES (?)",
            (worker,),
        )
        column = "accepted_shares" if accepted else "rejected_shares"
        self.connection.execute(
            f"UPDATE worker_counters SET {column} = {column} + 1 WHERE worker = ?",
            (worker,),
        )
        self.connection.commit()

    def record_duplicate(self, *, worker: str) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO worker_counters(worker) VALUES (?)",
            (worker,),
        )
        self.connection.execute(
            "UPDATE worker_counters SET duplicate_shares = duplicate_shares + 1 "
            "WHERE worker = ?",
            (worker,),
        )
        self.connection.commit()

    def record_discovery(
        self,
        *,
        worker: str,
        block_hash: str,
        height: int | None,
        nonce: int,
        extranonce2: str,
        job_id: str | None = None,
        run_id: str | None = None,
        catalog_pass: int | None = None,
    ) -> None:
        timestamp = _now()
        self.connection.execute(
            """
            INSERT INTO discoveries(
                worker, block_hash, height, first_found_at, last_found_at,
                find_count, nonce, extranonce2
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(worker, block_hash) DO UPDATE SET
                last_found_at = excluded.last_found_at,
                find_count = discoveries.find_count + 1
            """,
            (
                worker,
                block_hash,
                height,
                timestamp,
                timestamp,
                f"{nonce:08x}",
                extranonce2,
            ),
        )
        if job_id is not None and run_id is not None and catalog_pass is not None:
            self.connection.execute(
                "INSERT OR IGNORE INTO discovery_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (worker, job_id, block_hash, run_id, catalog_pass, timestamp,
                 f"{nonce:08x}", extranonce2),
            )
        self.connection.commit()

    def summary(self) -> dict[str, Any]:
        workers: list[dict[str, Any]] = []
        names = self.connection.execute(
            """
            SELECT worker FROM worker_counters
            UNION SELECT worker FROM attempts
            UNION SELECT worker FROM discoveries
            ORDER BY worker
            """
        ).fetchall()
        for (worker,) in names:
            attempts = self.connection.execute(
                "SELECT COUNT(*), COUNT(DISTINCT block_hash) FROM attempts WHERE worker = ?",
                (worker,),
            ).fetchone()
            discoveries = self.connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(find_count), 0) FROM discoveries WHERE worker = ?",
                (worker,),
            ).fetchone()
            counters = self.connection.execute(
                "SELECT accepted_shares, rejected_shares, duplicate_shares "
                "FROM worker_counters WHERE worker = ?",
                (worker,),
            ).fetchone() or (0, 0, 0)
            workers.append(
                {
                    "worker": worker,
                    "jobs_served": attempts[0],
                    "artifacts_tested": attempts[1],
                    "artifacts_found": discoveries[0],
                    "rediscovery_submissions": discoveries[1],
                    "accepted_shares": counters[0],
                    "rejected_shares": counters[1],
                    "duplicate_shares": counters[2],
                }
            )
        return {"database": str(self.path), "workers": workers}

    def artifact_outcomes(
        self, block_hashes: set[str], *, run_id: str | None = None,
        catalog_pass: int | None = None,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Return per-worker attempt and discovery history for one catalog."""

        outcomes: dict[str, dict[str, dict[str, Any]]] = {}
        attempts = self.connection.execute(
            """
            SELECT worker, block_hash, MIN(sent_at), MAX(sent_at), COUNT(*)
            FROM attempts GROUP BY worker, block_hash
            """
        ).fetchall()
        for worker, block_hash, first_sent, last_sent, count in attempts:
            if block_hash not in block_hashes:
                continue
            outcomes.setdefault(worker, {})[block_hash] = {
                "attempted": True,
                "found": False,
                "first_sent_at": first_sent,
                "last_sent_at": last_sent,
                "attempt_count": count,
                "current_attempted": False,
                "previous_attempted": count > 0,
            }
        current_attempts = self.connection.execute(
            """SELECT worker, block_hash, COUNT(*) FROM attempts
               WHERE run_id = ? AND catalog_pass = ? GROUP BY worker, block_hash""",
            (run_id, catalog_pass),
        ).fetchall()
        for worker, block_hash, count in current_attempts:
            if block_hash not in block_hashes:
                continue
            outcome = outcomes.setdefault(worker, {}).setdefault(block_hash, {})
            outcome["current_attempted"] = count > 0
            outcome["previous_attempted"] = outcome.get("attempt_count", 0) > count
        discoveries = self.connection.execute(
            """
            SELECT worker, block_hash, first_found_at, last_found_at,
                   find_count, nonce, extranonce2
            FROM discoveries
            """
        ).fetchall()
        for row in discoveries:
            worker, block_hash = row[:2]
            if block_hash not in block_hashes:
                continue
            outcome = outcomes.setdefault(worker, {}).setdefault(
                block_hash, {"attempted": True}
            )
            outcome.update(
                {
                    "found": True,
                    "first_found_at": row[2],
                    "last_found_at": row[3],
                    "find_count": row[4],
                    "nonce": row[5],
                    "extranonce2": row[6],
                }
            )
        current_finds = self.connection.execute(
            """SELECT worker, block_hash, COUNT(*) FROM discovery_events
               WHERE run_id = ? AND catalog_pass = ? GROUP BY worker, block_hash""",
            (run_id, catalog_pass),
        ).fetchall()
        for worker, block_hash, count in current_finds:
            if block_hash in block_hashes:
                outcome = outcomes.setdefault(worker, {}).setdefault(block_hash, {})
                outcome["current_found"] = count > 0
                outcome["current_find_count"] = count
        for worker_outcomes in outcomes.values():
            for outcome in worker_outcomes.values():
                outcome.setdefault("current_attempted", False)
                outcome.setdefault("current_found", False)
                outcome.setdefault("current_find_count", 0)
                outcome.setdefault("previous_attempted", False)
                outcome["previous_found"] = outcome.get(
                    "find_count", 0
                ) > outcome["current_find_count"]
        return outcomes


def render_summary(path: Path) -> str:
    tracker = ArtifactTracker(path)
    try:
        return json.dumps(tracker.summary(), indent=2, sort_keys=True)
    finally:
        tracker.close()
