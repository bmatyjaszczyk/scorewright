# scorewright

[![CI](https://github.com/bmatyjaszczyk/scorewright/actions/workflows/ci.yml/badge.svg)](https://github.com/bmatyjaszczyk/scorewright/actions/workflows/ci.yml)
![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**Product data in, checked scores and summaries out.** A Python pipeline that accepts product
data through an API, validates prices as an append-only event log, scores products with a
transparent weighted engine, and lets an LLM write summaries that must pass deterministic
checks before they are published.

[AIScored](https://aiscored.co.uk), a UK supplement comparison site, is based on scorewright.
Built by [Bartosz Matyjaszczyk](https://github.com/bmatyjaszczyk).

<p align="center"><img src="docs/pipeline.svg" width="100%" alt="The pipeline: intake, prices, score, summaries and export, each stage writing its own tables, inside a scheduled job that runs one at a time."></p>

| | |
|---|---|
| **Language** | Python 3.12 and 3.13, `mypy --strict` over code and tests |
| **Stack** | FastAPI, pydantic, SQLite (WAL), Jinja2, uv |
| **LLM** | Claude Code CLI behind a small interface; an offline client for the demo |
| **Tests** | 247 tests, 99% line and branch coverage, property-based tests with Hypothesis |

## Try it

Needs [uv](https://docs.astral.sh/uv/). No account, API key or network.

```bash
git clone https://github.com/bmatyjaszczyk/scorewright
cd scorewright
uv sync
uv run scorewright demo
```

The demo loads three days of data for twelve fictional supplements. On day 2 one price more
than doubles and is held as suspicious. On day 3 it is read again and confirmed, and a reading
from before day 2 arrives late and is ignored. Then the daily job runs:

```
  backup     ok           0.01s
  prices     ok           0.00s
  score      ok           0.02s
  summaries  ok           0.01s
  export     ok           0.01s
daily: ok
report: var/export/index.html
```

<p align="center"><img src="docs/report.png" width="720" alt="The demo report: magnesium products ranked by score, each with a summary, pros, cons and current prices."></p>

## Intake: a batch is stored exactly once, or not at all

`POST /v1/batches` (or `scorewright ingest`) takes products, price readings and reviews. A batch
is validated as a whole: types and ranges, money with at most two decimal places,
timezone-aware times no later than its arrival, no duplicates, every product it mentions known.
Then it is written in one transaction. The batch id makes retries safe. Products are patched: a
field a batch leaves out keeps its value, and a batch submitted earlier cannot overwrite newer
data.

| Request | Answer | Written |
|---|---|---|
| A new batch | `201` with a report | Everything in it |
| The same batch again | `200`, the first report | Nothing |
| New content under a used id, or a reading that contradicts a stored one | `409` | Nothing |
| Invalid, an unknown product, or dated in the future | `422` | Nothing |
| Database locked for too long | `503` with `Retry-After` | Nothing |
| Missing or wrong API key | `401` | Nothing |

```bash
uv run scorewright init
SCOREWRIGHT_API_KEY=change-me uv run scorewright serve &
curl -s localhost:8000/v1/batches -H 'X-API-Key: change-me' \
  -H 'Content-Type: application/json' --data @examples/batch.json
```

## Prices: an event log decided by pure rules

Readings are never overwritten. Each is decided once by
[`prices/rules.py`](src/scorewright/prices/rules.py) and the decision is stored beside it with
its reason, so every price shown traces back to the reading that set it. Money is integer pence
throughout.

| Decision | When |
|---|---|
| `accepted` | The first price, or a change within 80% |
| `held` | A larger change: usually a reading error upstream, such as a multipack |
| `confirmed` | A held price read again at least 12 hours later |
| `out_of_stock` | Not listed or unavailable; the last price is kept |
| `stale` | Older than the reading already accepted |

Current prices are derived state. `ledger.replay()` rebuilds them from the log in the order the
decisions were made, and a property-based test checks that the stored state always equals the
rebuild, whatever order readings arrive in and even when the clock steps back.

## Scoring: deterministic, and says what went into it

Every weight and threshold lives in a YAML profile
([`examples/scoring.yaml`](examples/scoring.yaml)) that is checked on load: weights sum to 1,
dose bands stay below the official upper levels, every pattern compiles.

| Component | From | Weight for magnesium |
|---|---|---|
| Composition | Form and daily dose against reference tables, or nutrient coverage | 0.40 |
| Efficacy | What reviewers report, tagged per review | 0.19 |
| Price | Cost per day against the category median, on a log scale | 0.135 |
| Satisfaction | Star ratings mapped across sources by percentile, shrunk towards the category mean | 0.11 |
| Side effects | What reviewers report, tagged per review | 0.10 |
| Certifications | Fixed tiers | 0.065 |

A component without data is left out and the other weights scale up; nothing is guessed. Each
stored score keeps its breakdown, the profile version and a hash of its inputs.

## Summaries: the LLM writes, rules decide

The model gets the facts with scores and prices removed and answers in a fixed JSON schema.
Deterministic checks then reject text that talks about scores or rankings, makes a health
claim, or contains a number that is not in the structured facts.

| Text from the model | Gate |
|---|---|
| “Gives 200 mg of magnesium a day as citrate” | approved |
| “Rated 81/100 by our engine” | rejected: mentions scores |
| “Good at preventing cramps” | rejected: health claim |
| “Gives 400 mg a day” (the label says 200) | rejected: number not in the facts |
| “5000 mg a day” (from a review, not the label) | rejected: number not in the facts |

A rejected summary is stored with its reasons and never exported. An approved one is shown only
while the facts it was written from are current. Summaries are keyed to a hash of their facts,
so a rerun pays only for products that changed. A fatal error stops the step at the first
call, three failures in a row stop it too, and each run has a call and cost budget.

## Jobs: one at a time, safe to rerun

`scorewright run daily` runs backup, prices, score, summaries and export under an exclusive
lock. Each step runs in a transaction or is idempotent per item, so a failed step leaves the
data as it was, and a SIGTERM during a deploy rolls back the running step.

| Exit code | Meaning |
|---|---|
| `0` | Every step ok |
| `2` | Degraded: finished, with problems such as stale prices |
| `1` | A step failed; later steps skipped |
| `75` | Another job holds the lock |

## When things go wrong

| Situation | Result |
|---|---|
| A reading is dated in the future | `422`: it would make every later real reading look stale |
| A price is misread upstream (×10) | Held until a later reading agrees |
| A seller stops sending prices | Reported as degraded; prices older than 7 days stop counting |
| The LLM invents a dose | Summary rejected with its reason; not exported |
| The LLM account is logged out | The step stops at the first call |
| A label changes and the rewrite fails | The outdated summary is withdrawn |
| A product has an unknown vertical | Reported and left unscored; the rest is scored |
| The job is killed mid-step | The step rolls back; the run is recorded as failed |
| The scoring profile has a mistake | Rejected on load, before any product is scored |
| The schema is behind, or a migration was edited | Every command refuses to start |

[docs/architecture.md](docs/architecture.md) has the full list and the guarantees behind it.

## Layout

```
src/scorewright/
  domain.py      frozen types shared by every stage
  money.py       integer pence
  intake/        batch schema, exactly-once service
  prices/        pure rules, ledger, health
  scoring/       profile checks, components, engine
  llm/           client, Claude CLI, offline client, gate
  jobs/          lock and runner, history, backups
  storage/       transactions, migrations, all SQL
  export/        rankings.json, HTML report
  api.py         FastAPI: intake and reads
  pipeline.py    steps and jobs
  cli.py         scorewright --help
```

The scoring engine and the price rules do no I/O and take `now` as an argument, so the parts
with the most logic are tested directly.

## Development

```bash
uv run pytest --cov      # 90% coverage gate
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

CI runs all of these and the demo on Python 3.12 and 3.13. The tests need no network: the LLM
is a fake and the database is SQLite in memory or in a temporary directory.

| Variable | Default | |
|---|---|---|
| `SCOREWRIGHT_DATA_DIR` | `var` | database, history, backups, export |
| `SCOREWRIGHT_SCORING_CONFIG` | `examples/scoring.yaml` | scoring profile |
| `SCOREWRIGHT_API_KEY` | unset | required for writes |
| `SCOREWRIGHT_LLM_MODEL` | `claude-opus-5-5` | model for the Claude CLI client |
| `SCOREWRIGHT_LLM_MAX_CALLS` | `200` | call budget per run |
| `SCOREWRIGHT_LLM_MAX_COST_USD` | unset | cost budget per run |
| `SCOREWRIGHT_TRUSTED_SOURCES` | empty | sources whose large changes skip the hold (any API-key holder can claim one) |

## Decisions

| | Decision | Why |
|---|---|---|
| [1](docs/adr/0001-sqlite-with-wal.md) | SQLite with WAL, not a database server | One writer at a time on one small server; all SQL in one module keeps a move to PostgreSQL contained |
| [2](docs/adr/0002-money-as-integer-pence.md) | Money as integer pence | Floats cannot hold 0.10 exactly; "the same price twice" must be an exact comparison |
| [3](docs/adr/0003-prices-as-an-append-only-log.md) | Prices as an append-only log | Every shown price is explained by a reading, and the state can be rebuilt and checked |
| [4](docs/adr/0004-transactions-per-step.md) | A transaction per step, not snapshot-and-restore | Restoring a snapshot would also erase batches accepted while the job ran |
| [5](docs/adr/0005-llm-writes-text-never-scores.md) | The LLM writes text, never scores | Model scores are inconsistent and unexplainable; the gate stops invented facts |
| [6](docs/adr/0006-missing-data-is-left-out.md) | Missing data is left out, never guessed | Filling gaps with averages rewards products for what is not known |

## License

MIT
