"""Job run history, in a database of its own so that restoring a backup keeps it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scorewright.domain import RunStatus
from scorewright.storage.db import connect, transaction
from scorewright.timeutil import to_iso, utcnow

RUNNING = "running"


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: int
    job: str
    status: str
    started_at: str
    finished_at: str | None
    steps: list[dict[str, Any]]
    error: str | None


class History:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect(path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS job_runs ("
            " id INTEGER PRIMARY KEY, job TEXT NOT NULL, status TEXT NOT NULL,"
            " started_at TEXT NOT NULL, finished_at TEXT,"
            " steps TEXT NOT NULL DEFAULT '[]', error TEXT)"
        )

    def close(self) -> None:
        self.conn.close()

    def start(self, job: str) -> int:
        """Record a new run. Call only while holding the job lock."""
        with transaction(self.conn):
            self._close_abandoned()
            row = self.conn.execute(
                "INSERT INTO job_runs (job, status, started_at) VALUES (?, ?, ?) RETURNING id",
                (job, RUNNING, to_iso(utcnow())),
            ).fetchall()[0]
        return int(row[0])

    def finish(
        self, run_id: int, status: RunStatus, steps: list[dict[str, Any]], error: str | None
    ) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE job_runs SET status = ?, finished_at = ?, steps = ?, error = ?"
                " WHERE id = ?",
                (status.value, to_iso(utcnow()), json.dumps(steps, default=str), error, run_id),
            )

    def recent(self, limit: int = 20) -> list[RunRecord]:
        return [
            RunRecord(
                id=r["id"],
                job=r["job"],
                status=r["status"],
                started_at=r["started_at"],
                finished_at=r["finished_at"],
                steps=json.loads(r["steps"]),
                error=r["error"],
            )
            for r in self.conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,))
        ]

    def _close_abandoned(self) -> None:
        """Runs start under the job lock, so a run still 'running' was abandoned."""
        self.conn.execute(
            "UPDATE job_runs SET status = ?, finished_at = ?, error = ? WHERE status = ?",
            (
                RunStatus.FAILED.value,
                to_iso(utcnow()),
                "abandoned: the process ended without finishing the run",
                RUNNING,
            ),
        )
