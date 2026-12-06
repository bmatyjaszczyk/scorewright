"""Job runner, run history and backups."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from scorewright.domain import RunStatus
from scorewright.jobs.backup import BackupError, backup
from scorewright.jobs.history import History
from scorewright.jobs.runner import (
    JobLockedError,
    Step,
    StepResult,
    exclusive_lock,
    run_job,
)
from scorewright.storage.db import connect, transaction
from tests.factories import ROOT, T0


@pytest.fixture
def history(tmp_path: Path) -> Iterator[History]:
    h = History(tmp_path / "history.db")
    yield h
    h.close()


def ok() -> StepResult:
    return StepResult(details={"n": 1})


def degraded() -> StepResult:
    return StepResult(status=RunStatus.DEGRADED, problems=("stale prices",))


def boom() -> StepResult:
    raise RuntimeError("boom")


def test_all_ok(history: History, tmp_path: Path) -> None:
    out = run_job("j", [Step("a", ok), Step("b", ok)], history, tmp_path / "lock")
    assert out.status is RunStatus.OK
    assert [s["step"] for s in out.steps] == ["a", "b"]
    [run] = history.recent()
    assert (run.job, run.status, run.error) == ("j", "ok", None)
    assert run.steps[0]["details"] == {"n": 1}


def test_degraded_step_does_not_stop_the_job(history: History, tmp_path: Path) -> None:
    out = run_job("j", [Step("a", degraded), Step("b", ok)], history, tmp_path / "lock")
    assert out.status is RunStatus.DEGRADED
    assert [s["status"] for s in out.steps] == ["degraded", "ok"]
    assert out.steps[0]["problems"] == ["stale prices"]


def test_failing_step_skips_the_rest(history: History, tmp_path: Path) -> None:
    ran: list[str] = []

    def later() -> StepResult:
        ran.append("later")
        return ok()

    out = run_job("j", [Step("a", boom), Step("b", later)], history, tmp_path / "lock")
    assert out.status is RunStatus.FAILED
    assert out.error == "RuntimeError: boom"
    assert ran == []
    assert history.recent()[0].steps[0]["error"] == "RuntimeError: boom"


def test_a_step_cannot_return_failed() -> None:
    with pytest.raises(ValueError, match="raises"):
        StepResult(status=RunStatus.FAILED)


def test_one_job_at_a_time(history: History, tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    with exclusive_lock(lock), pytest.raises(JobLockedError, match=f"pid {os.getpid()}"):
        run_job("j", [Step("a", ok)], history, lock)
    assert run_job("j", [Step("a", ok)], history, lock).status is RunStatus.OK


def test_sigterm_fails_the_run_and_restores_the_handler(history: History, tmp_path: Path) -> None:
    before = signal.getsignal(signal.SIGTERM)

    def killed() -> StepResult:
        os.kill(os.getpid(), signal.SIGTERM)
        return ok()  # pragma: no cover  (the signal raises first)

    out = run_job("j", [Step("a", killed)], history, tmp_path / "lock")
    assert out.status is RunStatus.FAILED
    assert out.error is not None
    assert "SIGTERM" in out.error
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_step_raising_system_exit_fails_the_run(history: History, tmp_path: Path) -> None:
    def exits() -> StepResult:
        raise SystemExit(3)

    out = run_job("j", [Step("a", exits)], history, tmp_path / "lock")
    assert out.status is RunStatus.FAILED
    assert history.recent()[0].status == "failed"


def test_except_exception_in_a_step_cannot_swallow_a_stop(history: History, tmp_path: Path) -> None:
    def careless() -> StepResult:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:  # pragma: no cover
            return ok()
        return ok()  # pragma: no cover

    out = run_job("j", [Step("a", careless)], history, tmp_path / "lock")
    assert out.status is RunStatus.FAILED


def test_sigterm_rolls_back_the_running_step(
    history: History, tmp_path: Path, file_db: Path
) -> None:
    conn = connect(file_db)

    def writes_then_killed() -> StepResult:
        with transaction(conn):
            conn.execute("INSERT INTO batches VALUES ('b', 's', 'h', 't', '{}')")
            os.kill(os.getpid(), signal.SIGTERM)
        return ok()  # pragma: no cover

    out = run_job("j", [Step("a", writes_then_killed)], history, tmp_path / "lock")
    assert out.status is RunStatus.FAILED
    assert conn.execute("SELECT count(*) FROM batches").fetchone()[0] == 0
    assert not conn.in_transaction
    conn.close()


def test_abandoned_runs_are_closed(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    History(db).close()
    script = textwrap.dedent(
        f"""
        import os
        from pathlib import Path
        from scorewright.jobs.history import History
        History(Path({str(db)!r})).start("crashed")
        os._exit(0)
        """
    )
    subprocess.run([sys.executable, "-c", script], check=True, cwd=ROOT)
    history = History(db)
    history.start("next")
    assert next(r for r in history.recent() if r.job == "crashed").status == "failed"
    history.close()


def test_backup_is_a_consistent_copy(file_db: Path, tmp_path: Path) -> None:
    with closing(sqlite3.connect(file_db)) as conn:
        conn.execute(
            "INSERT INTO batches VALUES ('b', 's', 'h', '2026-01-01T00:00:00.000000+00:00', '{}')"
        )
        conn.commit()
        path = backup(file_db, tmp_path / "backups", T0)
    with closing(sqlite3.connect(path)) as copy:
        assert copy.execute("SELECT batch_id FROM batches").fetchall() == [("b",)]
    assert not list((tmp_path / "backups").glob("*.partial"))


def test_backups_are_pruned(file_db: Path, tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    paths = [backup(file_db, folder, T0 + timedelta(minutes=i), keep=3) for i in range(5)]
    assert sorted(folder.glob("*.db")) == paths[-3:]
    with pytest.raises(ValueError, match="keep"):
        backup(file_db, folder, T0, keep=0)


def test_backup_of_a_broken_file_fails(tmp_path: Path) -> None:
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database" * 100)
    with pytest.raises(BackupError):
        backup(bad, tmp_path / "backups", T0)
    assert not list((tmp_path / "backups").iterdir())
