"""The pipeline's steps and the jobs made of them.

    backup -> prices -> score -> summaries -> export

Every step is safe to rerun.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial

from scorewright.domain import RunStatus
from scorewright.export import site
from scorewright.jobs import backup as backups
from scorewright.jobs.runner import Step, StepResult
from scorewright.llm.client import Budget, LLMClient
from scorewright.llm.summaries import write_summaries
from scorewright.prices import health, ledger
from scorewright.prices.rules import PricePolicy
from scorewright.scoring.config import ScoringConfig
from scorewright.scoring.engine import gather, inputs_hash, score_catalogue, unscorable
from scorewright.settings import Settings
from scorewright.storage import repository as repo
from scorewright.storage.db import transaction
from scorewright.timeutil import to_iso, utcnow


@dataclass(frozen=True, slots=True)
class Context:
    conn: sqlite3.Connection
    settings: Settings
    config: ScoringConfig
    llm: Callable[[], LLMClient]  # created only if the summaries step runs


def backup_step(ctx: Context) -> StepResult:
    path = backups.backup(ctx.settings.db_path, ctx.settings.backups_dir, utcnow())
    return StepResult(details={"file": path.name})


def prices_step(ctx: Context) -> StepResult:
    policy = PricePolicy(trusted_sources=ctx.settings.trusted_sources)
    now = utcnow()
    report = ledger.process(ctx.conn, policy, now)
    state = health.assess(
        list(repo.current_prices(ctx.conn).values()),
        list(repo.pending_swings(ctx.conn).values()),
        now,
    )
    return StepResult(
        status=state.status,
        details={**asdict(report), "sellers": [asdict(s) for s in state.sellers]},
        problems=tuple(state.problems),
    )


def score_step(ctx: Context) -> StepResult:
    """Rescore the catalogue in one write transaction; unchanged scores are not rewritten."""
    now = utcnow()
    with transaction(ctx.conn):
        catalogue = gather(
            repo.list_products(ctx.conn),
            repo.reviews_by_product(ctx.conn),
            repo.offers_by_product(ctx.conn),
        )
        scores = score_catalogue(catalogue, ctx.config, now)
        before = repo.scores(ctx.conn)
        changed = 0
        for item in catalogue:
            pid = item.product.id
            if pid not in scores:
                continue
            digest = inputs_hash(item, ctx.config)
            old = before.get(pid)
            if old is not None and old.inputs_sha256 == digest and old.score == scores[pid]:
                continue
            changed += 1
            repo.save_score(ctx.conn, pid, scores[pid], digest, to_iso(now))
    unscored = sorted(pid for pid, s in scores.items() if s.overall is None)
    unknown = unscorable(catalogue, ctx.config)
    return StepResult(
        status=RunStatus.DEGRADED if unknown else RunStatus.OK,
        details={"scored": len(scores) - len(unscored), "unscored": unscored, "changed": changed},
        problems=tuple(f"{pid}: vertical not in the scoring profile" for pid in unknown),
    )


def summaries_step(ctx: Context) -> StepResult:
    report = write_summaries(
        ctx.conn,
        ctx.llm(),
        Budget(max_calls=ctx.settings.llm_max_calls, max_cost_usd=ctx.settings.llm_max_cost_usd),
        utcnow(),
    )
    problems = list(report.failures)
    if report.stopped:
        problems.insert(0, f"stopped: {report.stopped}")
    status = RunStatus.DEGRADED if problems else RunStatus.OK
    return StepResult(status=status, details=asdict(report), problems=tuple(problems))


def export_step(ctx: Context) -> StepResult:
    return StepResult(details=site.export(ctx.conn, ctx.settings.export_dir, utcnow()))


STEPS: dict[str, Callable[[Context], StepResult]] = {
    "backup": backup_step,
    "prices": prices_step,
    "score": score_step,
    "summaries": summaries_step,
    "export": export_step,
}

JOBS: dict[str, tuple[str, ...]] = {
    "daily": ("backup", "prices", "score", "summaries", "export"),
    "rescore": ("prices", "score", "export"),
}


def steps_for(job: str, ctx: Context) -> list[Step]:
    if job not in JOBS:
        raise KeyError(f"unknown job {job!r}; known: {', '.join(sorted(JOBS))}")
    return [Step(name, partial(STEPS[name], ctx)) for name in JOBS[job]]
