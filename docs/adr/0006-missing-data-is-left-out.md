# 6. Missing data is left out, never guessed

**Status:** accepted

## Context

Products differ in what is known about them: some have a checked label, some have no
reviews, some have no fresh price. Filling the gaps with averages or defaults rewards products
for missing data.

## Decision

A component without data is left out and the weights of the others are scaled up. Without
any review evidence there is no overall score. Where a category needs a component (a label
for single-nutrient supplements), a product without it is scored but marked incomplete, and
rankings put it after the complete ones.

## Consequences

- A score always says which weights it used and what was missing (`breakdown`).
- Sparse categories rank fewer products, which is the honest result.
