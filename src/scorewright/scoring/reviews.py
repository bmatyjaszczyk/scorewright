"""Efficacy and side effects, from what reviewers say (tags supplied with each review)."""

from __future__ import annotations

import statistics
from collections.abc import Sequence

from scorewright.domain import Review

SIDE_EFFECT_WEIGHT = {"none": 0, "mild": 1, "serious": 2}


def raw_efficacy(reviews: Sequence[Review]) -> tuple[float | None, int]:
    """Works 100, mixed 50, no effect 0. Reviews that do not say are left out."""
    said = [r.efficacy for r in reviews if r.efficacy is not None]
    if not said:
        return None, 0
    return statistics.fmean((e + 1) * 50 for e in said), len(said)


def raw_side_effects(reviews: Sequence[Review]) -> tuple[float | None, int]:
    """100 minus the side-effect rate among tagged reviews (serious counts twice), scaled so
    that one review in five reporting a mild effect gives 60."""
    tagged = [r for r in reviews if r.side_effect is not None]
    if not tagged:
        return None, 0
    rate = sum(SIDE_EFFECT_WEIGHT[r.side_effect or "none"] for r in tagged) / len(tagged)
    return max(0.0, 100 - 200 * rate), len(tagged)


def stretch(value: float, factor: float) -> float:
    """Spread values that bunch near the top: 100 - factor x the shortfall, floored at 0."""
    return max(0.0, 100 - factor * (100 - value))
