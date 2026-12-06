# scorewright

[![CI](https://github.com/bmatyjaszczyk/scorewright/actions/workflows/ci.yml/badge.svg)](https://github.com/bmatyjaszczyk/scorewright/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-MIT-green)

A data pipeline that accepts product data through an API, validates prices as an event log,
scores products with a transparent weighted engine, and has an LLM write summaries that must
pass deterministic checks before they are published.

[AIScored](https://aiscored.co.uk), a UK supplement comparison site, is based on scorewright.

```
intake ─► prices ─► score ─► summaries ─► export
 (API)   (event log)  (engine)  (LLM + gate)  (JSON, HTML)
```

## Try it

Requires [uv](https://docs.astral.sh/uv/). Run from a checkout; no account or network needed.

```bash
uv sync
uv run scorewright demo
```

The demo loads three days of data for twelve fictional supplements. On day 2 one price more
than doubles and is held; on day 3 it is read again and confirmed, and a reading from before
day 2 arrives late and is ignored. Then the daily job runs and writes `var/export/index.html`
and `var/export/rankings.json`.

## Intake

`POST /v1/batches` (or `scorewright ingest`) accepts products, price readings and reviews.
A batch is validated as a whole and stored in one transaction; the batch id makes retries
safe.

| Request | Response |
|---|---|
| New batch | `201` with a report of what was stored |
| Same batch again | `200` with the first report; nothing written |
| Used id with new content, or a record contradicting a stored one | `409` |
| Invalid, unknown product, or dated in the future | `422` |
| Database busy | `503` with `Retry-After` |

```bash
uv run scorewright init
SCOREWRIGHT_API_KEY=change-me uv run scorewright serve &
curl -s localhost:8000/v1/batches -H 'X-API-Key: change-me' \
  -H 'Content-Type: application/json' --data @examples/batch.json
```

## Prices

Readings are never overwritten. Each is decided once by pure rules
([`prices/rules.py`](src/scorewright/prices/rules.py)) and the decision is stored beside it.

| Decision | When |
|---|---|
| `accepted` | First price, or a change within 80% |
| `held` | A larger change, usually a reading error upstream |
| `confirmed` | A held price read again at least 12 hours later |
| `out_of_stock` | Not listed or unavailable; the last price is kept |
| `stale` | Older than the reading already accepted |

## Scoring

Every weight and threshold lives in a YAML profile
([`examples/scoring.yaml`](examples/scoring.yaml)), validated on load.

| Component | From |
|---|---|
| satisfaction | Star ratings, mapped across sources by percentile and shrunk towards the category mean |
| efficacy, side effects | What reviewers report, tagged per review |
| composition | Form and daily dose against reference tables, or nutrient coverage |
| price | Cost per day against the category median, on a log scale |
| certifications | Fixed tiers |

A missing component is left out and the other weights rescaled
([ADR 6](docs/adr/0006-missing-data-is-left-out.md)).

## Summaries

The model sees the facts without scores or prices and answers in a fixed JSON schema. The
gate rejects text that mentions scores or rankings, makes a health claim, or contains a
number that is not in the structured facts. Rejected text is stored with its reasons and
never exported; approved text is withdrawn when its facts change. Fatal LLM errors stop the
step at once, transient ones are retried, and each run has a call and cost budget.

## Jobs

`scorewright run daily` runs backup, prices, score, summaries and export under an exclusive
lock; every step is safe to rerun. Exit codes: `0` ok, `2` degraded (for example stale
prices), `1` failed, `75` another job is running.

## Development

```bash
uv run pytest --cov      # 90% coverage gate
uv run ruff check . && uv run ruff format --check .
uv run mypy              # strict, src and tests
```

| Variable | Default | |
|---|---|---|
| `SCOREWRIGHT_DATA_DIR` | `var` | database, history, backups, export |
| `SCOREWRIGHT_SCORING_CONFIG` | `examples/scoring.yaml` | scoring profile |
| `SCOREWRIGHT_API_KEY` | unset | required for writes |
| `SCOREWRIGHT_LLM_MODEL` | `claude-opus-5-5` | model for the Claude CLI client |
| `SCOREWRIGHT_LLM_MAX_CALLS` | `200` | call budget per run |
| `SCOREWRIGHT_LLM_MAX_COST_USD` | unset | cost budget per run |
| `SCOREWRIGHT_TRUSTED_SOURCES` | empty | sources whose large changes skip the hold (any API-key holder can claim one) |

[Architecture](docs/architecture.md) covers the modules, guarantees and failure modes;
[docs/adr](docs/adr) records the main decisions.

## License

MIT
