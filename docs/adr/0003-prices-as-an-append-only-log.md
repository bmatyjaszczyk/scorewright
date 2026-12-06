# 3. Prices as an append-only log with derived state

**Status:** accepted

## Context

Price readings arrive from feeds that are late, repeated, out of order, or wrong (a
multipack read as a single, a per-unit price). Overwriting a "current price" row loses the
reason a price is shown, and makes errors impossible to audit or undo.

## Decision

Every reading is appended to `price_observations` and never edited, except to record the one
decision made about it and why. The accepted state (`current_prices`, `pending_swings`) is
derived by folding the decisions with pure rules (`prices/rules.py`). Large changes are held
until a later reading confirms them.

## Consequences

- Every price shown can be explained by pointing at the reading that set it.
- The derived state can be rebuilt from the log (`ledger.replay`), in the order the decisions
  were made; a property-based test checks that it always equals the stored state.
