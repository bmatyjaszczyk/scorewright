"""Run named steps in order under an exclusive lock, recording each run.

A degraded step is recorded and the job goes on; an exception fails the job. SIGTERM is
raised inside the running step, so its transaction rolls back.
"""

from __future__ import annotations

import fcntl
import os
import signal
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from scorewright.domain import RunStatus
from scorewright.jobs.history import History


class JobLockedError(RuntimeError):
    pass


class InterruptedRunError(BaseException):
    """The process was asked to stop while a step was running. A BaseException, like
    KeyboardInterrupt, so an `except Exception` inside step code cannot swallow it."""


@dataclass(frozen=True, slots=True)
class StepResult:
    status: RunStatus = RunStatus.OK
    details: dict[str, Any] = field(default_factory=dict)
    problems: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status is RunStatus.FAILED:
            raise ValueError("a failing step raises; it does not return FAILED")


@dataclass(frozen=True, slots=True)
class Step:
    name: str
    run: Callable[[], StepResult]


@dataclass(frozen=True, slots=True)
class JobOutcome:
    status: RunStatus
    steps: list[dict[str, Any]]
    error: str | None


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.pread(fd, 200, 0).decode("utf-8", "replace").strip()
            raise JobLockedError(f"another job is running ({holder or 'unknown'})") from None
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"pid {os.getpid()}".encode(), 0)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


@contextmanager
def _sigterm_raises() -> Iterator[None]:
    def handler(signum: int, _frame: FrameType | None) -> None:
        raise InterruptedRunError(f"stopped by signal {signal.Signals(signum).name}")

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_job(name: str, steps: Sequence[Step], history: History, lock_path: Path) -> JobOutcome:
    with exclusive_lock(lock_path):
        run_id = history.start(name)
        records: list[dict[str, Any]] = []
        status, error = RunStatus.OK, None
        try:
            with _sigterm_raises():
                for step in steps:
                    started = time.monotonic()
                    try:
                        result = step.run()
                    except BaseException as exc:
                        records.append(_record(step.name, RunStatus.FAILED, started, error=exc))
                        raise
                    records.append(_record(step.name, result.status, started, result=result))
                    if result.status is RunStatus.DEGRADED:
                        status = RunStatus.DEGRADED
        except BaseException as exc:
            status, error = RunStatus.FAILED, f"{type(exc).__name__}: {exc}"
        finally:
            history.finish(run_id, status, records, error)
        return JobOutcome(status, records, error)


def _record(
    name: str,
    status: RunStatus,
    started: float,
    *,
    result: StepResult | None = None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "step": name,
        "status": status.value,
        "seconds": round(time.monotonic() - started, 3),
    }
    if result is not None:
        record["details"] = result.details
        record["problems"] = list(result.problems)
    if error is not None:
        record["error"] = f"{type(error).__name__}: {error}"
    return record
