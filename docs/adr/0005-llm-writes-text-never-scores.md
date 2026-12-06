# 5. The LLM writes text; it never decides a score

**Status:** accepted

## Context

Asking a model to score products gives numbers that are inconsistent between runs and cannot
be explained. Free text from a model can also state things that are not true, and in this
domain an invented dose or a health claim is the expensive mistake.

## Decision

Scores come from a deterministic engine with a published profile. The model receives facts
with the scores removed and writes a summary in a fixed schema. Deterministic checks then
reject any text that mentions scores or rankings, makes a health claim, or contains a number
that is not in the facts. Rejected text is stored with its reasons and never exported.

## Consequences

- The same data always gives the same score, and the score can be explained line by line.
- The gate is conservative: a correct sentence with an unlisted number is rejected too. That
  is the intended trade.
- The model sits behind a small interface (`LLMClient`), so tests use a fake, the demo uses
  offline templates, and the provider can change without touching the pipeline.
