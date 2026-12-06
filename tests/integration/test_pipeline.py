"""The pipeline end to end, with summaries from fake and offline clients."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scorewright import cli, demo
from scorewright.api import create_app
from scorewright.domain import RunStatus
from scorewright.intake.service import accept
from scorewright.llm import errors
from scorewright.llm.client import JSON, Budget, Completion, LLMClient
from scorewright.llm.offline import OfflineClient
from scorewright.llm.summaries import write_summaries
from scorewright.pipeline import Context, score_step, steps_for
from scorewright.prices import ledger
from scorewright.prices.rules import PricePolicy
from scorewright.scoring.config import ScoringConfig
from scorewright.settings import Settings
from scorewright.storage import repository as repo
from scorewright.storage.db import connect
from scorewright.timeutil import utcnow
from tests.factories import CATALOGUE, FakeClient, batch, product, settings_for

Loaded = tuple[sqlite3.Connection, Settings]


class Failing:
    model = "failing"

    def __init__(self, error: errors.LLMError) -> None:
        self.error = error
        self.calls = 0

    def complete(self, prompt: str, *, system: str, schema: JSON) -> Completion:
        self.calls += 1
        raise self.error


@pytest.fixture
def loaded(tmp_path: Path) -> Iterator[Loaded]:
    """A database holding the three demo days, the first two already decided."""
    settings = settings_for(tmp_path)
    cli.init_db(settings)
    conn = connect(settings.db_path)
    days = demo.batches(CATALOGUE, utcnow())
    for n, day in enumerate(days, start=1):
        accept(conn, day, day.submitted_at)
        if n < len(days):
            ledger.process(conn, PricePolicy(), day.submitted_at)
    yield conn, settings
    conn.close()


def context(
    conn: sqlite3.Connection, settings: Settings, config: ScoringConfig, llm: LLMClient
) -> Context:
    return Context(conn=conn, settings=settings, config=config, llm=lambda: llm)


def run_steps(ctx: Context, job: str = "daily") -> dict[str, Any]:
    return {step.name: step.run() for step in steps_for(job, ctx)}


def test_daily_job_end_to_end(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    results = run_steps(context(conn, settings, config, OfflineClient()))
    assert all(r.status is RunStatus.OK for r in results.values())
    decisions = dict(
        conn.execute(
            "SELECT decision, count(*) FROM price_observations GROUP BY decision"
        ).fetchall()
    )
    assert decisions["held"] == 1
    assert decisions["confirmed"] == 1
    assert decisions["stale"] == 1
    assert decisions["out_of_stock"] == 1
    assert results["score"].details["scored"] == 12
    assert results["summaries"].details["approved"] == 12

    exported = json.loads((settings.export_dir / "rankings.json").read_text())
    magnesium = next(c for c in exported["categories"] if c["category"] == "magnesium")
    overall = [p["overall"] for p in magnesium["products"] if p["complete"]]
    assert overall == sorted(overall, reverse=True)
    assert magnesium["products"][-1]["id"] == "mg-006"  # no label: incomplete, ranked last
    assert "<table>" in (settings.export_dir / "index.html").read_text()
    assert len(list(settings.backups_dir.glob("*.db"))) == 1


def dump(conn: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables}  # noqa: S608


def test_a_second_run_changes_nothing(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    run_steps(context(conn, settings, config, OfflineClient()), "daily")
    before = dump(conn)
    rankings = (settings.export_dir / "rankings.json").read_text()
    again = run_steps(context(conn, settings, config, OfflineClient()), "rescore")
    assert again["prices"].details["decided"] == 0
    assert again["score"].details["changed"] == 0
    assert dump(conn) == before  # not a row, not a timestamp
    after = json.loads((settings.export_dir / "rankings.json").read_text())
    assert after["categories"] == json.loads(rankings)["categories"]


def test_a_rerun_writes_no_new_summaries(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    run_steps(context(conn, settings, config, OfflineClient()))
    again = run_steps(context(conn, settings, config, OfflineClient()))
    assert again["summaries"].details["unchanged"] == 12


def test_an_outdated_summary_is_withdrawn_even_when_the_rewrite_fails(
    loaded: Loaded, config: ScoringConfig
) -> None:
    """Relabel and an LLM outage: the old text states a dose that is no longer true."""
    conn, settings = loaded
    run_steps(context(conn, settings, config, OfflineClient()))
    stored = repo.get_product(conn, "mg-001")
    assert stored is not None
    assert stored.ingredients is not None
    label = [
        {
            "nutrient": i.nutrient,
            "compound": i.compound,
            "per_day": (i.per_day or 0) / 2,
            "unit": i.unit,
        }
        for i in stored.ingredients
    ]
    relabel = batch(
        "relabel",
        submitted_at=utcnow().isoformat(),
        products=[product("mg-001", name=stored.name, ingredients=label)],
    )
    accept(conn, relabel, utcnow())
    results = run_steps(context(conn, settings, config, Failing(errors.OverloadedError("busy"))))
    assert results["summaries"].status is RunStatus.DEGRADED
    exported = json.loads((settings.export_dir / "rankings.json").read_text())
    by_id = {p["id"]: p for c in exported["categories"] for p in c["products"]}
    assert by_id["mg-001"]["summary"] is None
    assert by_id["mg-002"]["summary"] is not None  # unchanged products keep theirs
    api = TestClient(create_app(lambda: connect(settings.db_path), api_key=None))
    assert api.get("/v1/products/mg-001").json()["summary"] is None


def test_the_html_report_escapes_what_came_from_outside(
    loaded: Loaded, config: ScoringConfig
) -> None:
    conn, settings = loaded
    rename = product("mg-001", name="<script>alert(1)</script>")
    accept(conn, batch("xss", submitted_at=utcnow().isoformat(), products=[rename]), utcnow())
    run_steps(context(conn, settings, config, OfflineClient()))
    html = (settings.export_dir / "index.html").read_text()
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_an_unknown_vertical_degrades_the_score_step_only(
    loaded: Loaded, config: ScoringConfig
) -> None:
    conn, settings = loaded
    odd = product("dog-1", category="dog-food", vertical="pets")
    accept(conn, batch("pets", submitted_at=utcnow().isoformat(), products=[odd]), utcnow())
    results = run_steps(context(conn, settings, config, OfflineClient()))
    assert results["score"].status is RunStatus.DEGRADED
    assert results["score"].problems == ("dog-1: vertical not in the scoring profile",)
    assert results["score"].details["scored"] == 12
    assert results["summaries"].details["approved"] == 12


def test_rejected_summaries_are_kept_but_not_published(
    loaded: Loaded, config: ScoringConfig
) -> None:
    conn, settings = loaded

    def boastful(prompt: str) -> dict[str, Any]:
        out = OfflineClient().complete(prompt, system="", schema={}).data
        return {**out, "best_for": "The top-ranked choice, scoring 99/100"}

    results = run_steps(context(conn, settings, config, FakeClient(boastful)))
    assert results["summaries"].details["rejected"] == 12
    stored = repo.summaries(conn)
    assert all(s.status == "rejected" for s in stored.values())
    exported = json.loads((settings.export_dir / "rankings.json").read_text())
    assert all(p["summary"] is None for c in exported["categories"] for p in c["products"])


def test_a_fatal_error_stops_at_once(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    score_step(context(conn, settings, config, OfflineClient()))
    llm = Failing(errors.AuthError("Not logged in"))
    report = write_summaries(conn, llm, Budget(max_calls=50), utcnow())
    assert llm.calls == 1
    assert report.stopped == "AuthError: Not logged in"


def test_repeated_failures_trip_the_breaker(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    score_step(context(conn, settings, config, OfflineClient()))
    llm = Failing(errors.OverloadedError("overloaded"))
    report = write_summaries(conn, llm, Budget(max_calls=50), utcnow())
    assert llm.calls == 3
    assert len(report.failures) == 3
    assert report.stopped == "3 failures in a row"


def test_answers_out_of_shape_count_as_failures(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    score_step(context(conn, settings, config, OfflineClient()))
    client = FakeClient(
        lambda prompt: (
            {"summary": "too short"}
            if not client.prompts[:-1]
            else OfflineClient().complete(prompt, system="", schema={}).data
        )
    )
    report = write_summaries(conn, client, Budget(max_calls=50), utcnow())
    assert report.failures == [f"{_first_scored(conn)}: answer out of shape (4 errors)"]
    assert report.approved == 11


def _first_scored(conn: sqlite3.Connection) -> str:
    return min(pid for pid, s in repo.scores(conn).items() if s.score.overall is not None)


def test_budget_stops_the_step(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    score_step(context(conn, settings, config, OfflineClient()))
    report = write_summaries(conn, OfflineClient(), Budget(max_calls=5), utcnow())
    assert report.approved == 5
    assert report.stopped is not None
    assert "call budget" in report.stopped


def test_unknown_job(loaded: Loaded, config: ScoringConfig) -> None:
    conn, settings = loaded
    with pytest.raises(KeyError, match="weekly"):
        steps_for("weekly", context(conn, settings, config, OfflineClient()))
