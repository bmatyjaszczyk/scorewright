"""Score products from validated data.

Exit codes: 0 ok, 1 failed, 2 degraded, 75 another job holds the lock.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import yaml
from pydantic import ValidationError

from scorewright import demo
from scorewright.domain import RunStatus
from scorewright.intake.schema import Batch
from scorewright.intake.service import (
    BatchConflictError,
    ConflictingRecordsError,
    FutureTimestampError,
    UnknownProductError,
    accept,
)
from scorewright.jobs.history import History
from scorewright.jobs.runner import JobLockedError, run_job
from scorewright.llm.client import ClaudeCLIClient, LLMClient
from scorewright.llm.offline import OfflineClient
from scorewright.pipeline import JOBS, Context, steps_for
from scorewright.prices import ledger
from scorewright.prices.rules import PricePolicy
from scorewright.scoring.config import load_config
from scorewright.settings import Settings
from scorewright.storage.db import connect
from scorewright.storage.migrate import MigrationError, apply_pending, check
from scorewright.timeutil import utcnow

EXIT_OK, EXIT_FAILED, EXIT_DEGRADED, EXIT_LOCKED = 0, 1, 2, 75
EXAMPLES = Path("examples")
_EXIT_CODES = {
    RunStatus.OK: EXIT_OK,
    RunStatus.DEGRADED: EXIT_DEGRADED,
    RunStatus.FAILED: EXIT_FAILED,
}
_REFUSED = (BatchConflictError, ConflictingRecordsError, FutureTimestampError, UnknownProductError)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = Settings.from_env()
    try:
        match args.command:
            case "init":
                applied = init_db(settings)
                print(f"database {settings.db_path}: applied {applied or 'nothing, up to date'}")
                return EXIT_OK
            case "ingest":
                return ingest(settings, args.files)
            case "run":
                return run(settings, args.job, args.llm)
            case "history":
                return history(settings)
            case "serve":
                return serve(settings, args.host, args.port)
            case _:
                return run_demo(settings)
    except (MigrationError, FileNotFoundError, ValidationError, yaml.YAMLError) as exc:
        print(f"scorewright {args.command}: {exc}", file=sys.stderr)
        return EXIT_FAILED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scorewright", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the data directory and apply migrations")
    ingest_cmd = sub.add_parser("ingest", help="accept batch files (JSON)")
    ingest_cmd.add_argument("files", nargs="+", type=Path)
    run_cmd = sub.add_parser("run", help="run a job")
    run_cmd.add_argument("job", choices=sorted(JOBS))
    run_cmd.add_argument(
        "--llm",
        choices=("claude", "offline"),
        default="claude",
        help="who writes summaries: the Claude CLI, or offline templates",
    )
    sub.add_parser("history", help="show recent job runs")
    serve_cmd = sub.add_parser("serve", help="run the HTTP API")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8000)
    sub.add_parser("demo", help="load three days of example data and run the daily job offline")
    return parser


def _open(settings: Settings) -> sqlite3.Connection:
    """Open the database, refusing a schema that does not match."""
    if not settings.db_path.exists():
        raise MigrationError(f"no database at {settings.db_path}: run `scorewright init`")
    conn = connect(settings.db_path)
    try:
        check(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def init_db(settings: Settings) -> list[int]:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(settings.db_path)
    try:
        return apply_pending(conn)
    finally:
        conn.close()


def ingest(settings: Settings, files: Sequence[Path]) -> int:
    conn = _open(settings)
    code = EXIT_OK
    try:
        for path in files:
            try:
                result = accept(conn, Batch.model_validate_json(path.read_bytes()), utcnow())
            except ValidationError as exc:
                print(f"{path}: invalid batch\n{exc}", file=sys.stderr)
                code = EXIT_FAILED
                continue
            except _REFUSED as exc:
                print(f"{path}: refused: {exc}", file=sys.stderr)
                code = EXIT_FAILED
                continue
            state = "already received" if result.replayed else "stored"
            print(f"{path}: {state} {json.dumps(result.report, sort_keys=True)}")
    finally:
        conn.close()
    return code


def run(settings: Settings, job: str, llm: str) -> int:
    config = load_config(settings.scoring_config)

    def client() -> LLMClient:
        return OfflineClient() if llm == "offline" else ClaudeCLIClient(model=settings.llm_model)

    with closing(_open(settings)) as conn, closing(History(settings.history_path)) as runs:
        ctx = Context(conn=conn, settings=settings, config=config, llm=client)
        try:
            outcome = run_job(job, steps_for(job, ctx), runs, settings.lock_path)
        except JobLockedError as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_LOCKED
    for step in outcome.steps:
        print(f"  {step['step']:<10} {step['status']:<9} {step['seconds']:>7.2f}s")
        for problem in step.get("problems", []):
            print(f"             - {problem}")
    print(f"{job}: {outcome.status.value}" + (f" ({outcome.error})" if outcome.error else ""))
    return _EXIT_CODES[outcome.status]


def history(settings: Settings) -> int:
    runs = History(settings.history_path)
    try:
        for r in runs.recent():
            print(f"#{r.id:<5} {r.job:<8} {r.status:<9} {r.started_at}  {r.error or ''}")
    finally:
        runs.close()
    return EXIT_OK


def serve(settings: Settings, host: str, port: int) -> int:
    import uvicorn  # noqa: PLC0415

    from scorewright.api import create_app  # noqa: PLC0415

    _open(settings).close()
    uvicorn.run(
        create_app(lambda: connect(settings.db_path), settings.api_key), host=host, port=port
    )
    return EXIT_OK


def run_demo(settings: Settings) -> int:
    """Three days of data, decided day by day as a scheduled job would, then the daily job."""
    path = EXAMPLES / "catalogue.json"
    if not path.exists():
        raise FileNotFoundError(f"{path} not found: run the demo from the repository root")
    init_db(settings)
    catalogue = json.loads(path.read_text(encoding="utf-8"))
    policy = PricePolicy(trusted_sources=settings.trusted_sources)
    conn = connect(settings.db_path)
    try:
        days = demo.batches(catalogue, utcnow())
        for day, batch in enumerate(days, start=1):
            result = accept(conn, batch, batch.submitted_at)
            print(f"day {day}: batch {batch.batch_id} {json.dumps(result.report, sort_keys=True)}")
            if day < len(days):  # the daily job decides the last day
                report = ledger.process(conn, policy, batch.submitted_at)
                print(f"        prices decided: {report.by_decision}")
    finally:
        conn.close()
    code = run(settings, "daily", "offline")
    print(f"report: {settings.export_dir / 'index.html'}")
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
