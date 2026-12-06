# Architecture

scorewright is a batch pipeline with an HTTP front door. Data comes in through intake, is
validated and stored once, and scheduled jobs turn it into prices, scores, summaries and
exports. Each stage reads from the database and writes back to it, so stages can be
rerun, tested and reasoned about one at a time.

```
                    ┌──────────────────────── scheduled job (one at a time) ────────────────────────┐
 POST /v1/batches   │                                                                               │
 scorewright ingest │   backup ──► prices ──► score ──► summaries ──► export                        │
        │           │      │         │          │           │            │                          │
        ▼           │      ▼         ▼          ▼           ▼            ▼                          │
  ┌──────────┐      │  backups/  current_prices scores   summaries   rankings.json                  │
  │  intake  │──────┼──► batches, products, reviews, price_observations (append-only)  index.html    │
  └──────────┘      └───────────────────────────────────────────────────────────────────────────────┘
                                         SQLite (WAL)              history.db: job runs
```

## Modules

| Package | Responsibility | Depends on |
|---|---|---|
| `domain` | Frozen types shared by every stage | nothing |
| `money`, `timeutil` | Integer pence; aware UTC timestamps stored as fixed-width ISO text | nothing |
| `storage` | Connections, transactions, migrations, all data SQL (`repository`) | `domain` |
| `intake` | The batch contract (pydantic) and exactly-once storage | `storage` |
| `prices` | Pure price rules, the ledger that applies them, price health | `storage` |
| `scoring` | Profile validation and the scoring engine: pure functions over plain data | `domain` |
| `llm` | Client interface, Claude CLI client, offline client, summaries and the quality gate | `storage` |
| `export` | rankings.json and the HTML report | `storage`, `scoring`, `llm` |
| `jobs` | Lock, runner, run history, backups | `storage` |
| `pipeline` | Binds the stages into steps and jobs | everything above |
| `api` | FastAPI: batch intake and product reads | `intake`, `export` |
| `cli`, `settings`, `demo` | Entry points, environment settings, the demo data | `pipeline` |

The scoring engine and the price rules do no I/O and take `now` as an argument. They are
the parts with the most logic, and they are tested directly, including with property-based
tests.

## Data flow and guarantees

**Intake.** A batch is validated as a whole: types, ranges, money with at most two decimal
places, timezone-aware times no later than receipt, no duplicates, every reference
resolvable. It is then stored in one transaction or not at all. The batch id makes delivery
idempotent; the content hash is taken over a canonical form, so "10.0" and "10.00" are the
same batch. A reading or review already stored is skipped when identical and refuses the
batch when it differs. Products are patched: fields a batch leaves out keep their value,
and a batch submitted before the one that last changed a product does not overwrite it.

**Prices.** `price_observations` is append-only. The ledger decides each undecided
observation exactly once (accepted, held, confirmed, out of stock, stale) and writes the
decision and its reason next to it. `current_prices` and `pending_swings` are derived state:
`ledger.replay()` rebuilds them from the decided log in decision order (a stored sequence,
not the clock). A property-based test checks that the stored state always equals the replay,
for any arrival order, split into runs, source, and a clock that repeats or steps back.

**Scores.** Computed from stored inputs for the whole catalogue (category means and price
medians need every product), read and written in one transaction. Each score stores its
breakdown, the profile version and a hash of the product's own inputs and the whole profile;
when a score changes and the hash does not, the change came from the rest of the catalogue.
Unchanged scores are not rewritten.

**Summaries.** Written by an LLM from facts without scores or prices, then checked by
deterministic rules. Each product is saved in its own transaction, keyed by a hash of its
facts, so a rerun after a crash continues where it stopped. Export and the API show an
approved summary only while that hash matches the current facts. Readers take one snapshot,
so they never mix states from before and after an intake commit.

**Jobs.** An exclusive file lock allows one job at a time. Each step runs in a transaction or
is idempotent per item, so a failure leaves the database as it was before the step. SIGTERM
is raised inside the running step, so a stop during a deploy rolls back and is recorded as a
failed run. Run history lives in its own database, so restoring a backup keeps it.

## Failure modes

| What goes wrong | What happens |
|---|---|
| A late batch carries older product data | The newer stored data stays; the report counts it as skipped |
| A reading is dated in the future | Refused: it would make every later real reading stale |
| A reading arrives after a newer one was accepted | Decided `stale`; the newer price stays |
| A reading is misparsed upstream (price ×10) | Held; accepted only if a later reading agrees |
| A seller stops sending prices | Health reports the seller as degraded; prices older than 7 days stop counting in scores |
| The LLM invents a dose or makes a health claim | Summary stored as rejected with its reasons; not exported |
| The LLM account is logged out or out of quota | The step stops at the first call instead of failing every product |
| The LLM is overloaded | Retried with back-off; three failed calls in a row stop the step |
| A label changes and the rewrite fails | The outdated summary is withdrawn from export and the API |
| A product has a vertical the profile does not know | Left unscored and reported; the step is degraded, the rest is scored |
| The job is killed mid-step | The step's transaction rolls back; the run is recorded as failed |
| The process dies without cleanup | The next run marks the orphaned run as abandoned |
| A second job starts while one runs | Exits with code 75 at once |
| The scoring profile has a mistake | Rejected on load, before any product is scored |
| An applied migration file is edited, or the schema is behind | Every command refuses to start |
| Names or summaries contain HTML | Escaped in the report |
