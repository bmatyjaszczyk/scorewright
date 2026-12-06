"""The command line."""

from __future__ import annotations

import fcntl
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from scorewright import cli, demo, pipeline
from scorewright.intake.service import accept
from scorewright.pipeline import Context
from scorewright.storage.db import connect
from scorewright.timeutil import utcnow
from tests.factories import CATALOGUE, EXAMPLE_CONFIG, ROOT, demo_batch


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(ROOT)  # the demo reads examples/ from the working directory
    monkeypatch.setenv("SCOREWRIGHT_DATA_DIR", str(tmp_path / "var"))
    monkeypatch.setenv("SCOREWRIGHT_SCORING_CONFIG", str(EXAMPLE_CONFIG))
    return tmp_path / "var"


def _always_locked(*_: Any) -> None:
    raise BlockingIOError


def test_demo_and_history(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["demo"]) == 0
    assert "daily: ok" in capsys.readouterr().out
    assert (env / "export" / "index.html").exists()
    assert cli.main(["history"]) == 0
    assert "daily" in capsys.readouterr().out


def test_demo_runs_again_on_the_same_data(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["demo"]) == 0
    assert cli.main(["demo"]) == 0
    assert "daily: ok" in capsys.readouterr().out


def test_demo_outside_the_repository(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["demo"]) == cli.EXIT_FAILED
    assert "repository root" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["run", "rescore"], ["ingest", "x.json"], ["serve"]])
def test_a_database_without_the_schema_is_refused(
    env: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    assert cli.main(command) == cli.EXIT_FAILED
    assert "scorewright init" in capsys.readouterr().err
    env.mkdir(parents=True)
    connect(env / "scorewright.db").close()
    assert cli.main(command) == cli.EXIT_FAILED
    assert "needs migrations" in capsys.readouterr().err


def test_a_broken_profile_is_reported(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["init"])
    broken = tmp_path / "broken.yaml"
    broken.write_text("version: [")
    monkeypatch.setenv("SCOREWRIGHT_SCORING_CONFIG", str(broken))
    assert cli.main(["run", "rescore"]) == cli.EXIT_FAILED
    assert "scorewright run:" in capsys.readouterr().err


def test_ingest_reports_each_file(
    env: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["init"])
    good = tmp_path / "good.json"
    good.write_text(json.dumps(demo_batch()))
    bad = tmp_path / "bad.json"
    bad.write_text('{"batch_id": "x"}')
    orphan = tmp_path / "orphan.json"
    orphan.write_text(json.dumps({**demo_batch(), "products": [], "reviews": []}))
    assert cli.main(["ingest", str(orphan)]) == 1
    assert "unknown product" in capsys.readouterr().err
    assert cli.main(["ingest", str(good), str(good)]) == 0
    assert "already received" in capsys.readouterr().out
    assert cli.main(["ingest", str(bad)]) == 1
    assert "invalid batch" in capsys.readouterr().err


def test_run_exit_codes(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.main(["init"])
    conn = connect(env / "scorewright.db")
    for day in demo.batches(CATALOGUE, utcnow() - timedelta(days=10)):
        accept(conn, day, day.submitted_at)
    conn.close()
    assert cli.main(["run", "rescore"]) == cli.EXIT_DEGRADED  # stale prices

    monkeypatch.setattr(fcntl, "flock", _always_locked)
    assert cli.main(["run", "rescore"]) == cli.EXIT_LOCKED


def test_run_failure(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.main(["init"])

    def broken(_: Context) -> Any:
        raise RuntimeError("disk full")

    monkeypatch.setitem(pipeline.STEPS, "prices", broken)
    assert cli.main(["run", "rescore", "--llm", "offline"]) == cli.EXIT_FAILED
