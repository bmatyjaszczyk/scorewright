# 2. Money as integer pence

**Status:** accepted

## Context

Prices are compared to decide whether a change is plausible, and shown to people. Binary
floats cannot hold 0.10 exactly, so equal prices can compare unequal and sums drift.

## Decision

Prices enter as decimal strings, are checked to have at most two decimal places (more is an
error, not something to round) and are stored and compared as integer pence. Formatting to
pounds happens only at the edge.

## Consequences

- "Seen the same price twice" is an exact integer comparison.
- Derived values that are not money (pence per day, a ratio to the median) may be floats; a
  stored price never is.
