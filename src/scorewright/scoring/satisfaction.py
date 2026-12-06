"""Star ratings, made comparable across sources.

Sources are not equally generous: where nearly every reviewer gives five stars, five stars
says less than it does where the average is 4.2. Each rating is replaced by the rating at
the same position (mid-percentile) in the reference source's distribution, then the mean is
pulled towards the category mean in proportion to how few ratings there are.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from itertools import pairwise

from scorewright.scoring.config import RatingsConfig

StarMapping = dict[str, dict[float, float]]


def mid_percentiles(counts: Counter[float]) -> dict[float, float]:
    """Rating -> share of ratings below it plus half the share equal to it."""
    total = sum(counts.values())
    out: dict[float, float] = {}
    below = 0
    for rating in sorted(counts):
        out[rating] = (below + counts[rating] / 2) / total
        below += counts[rating]
    return out


def star_mapping(ratings: Iterable[tuple[str, float]], cfg: RatingsConfig) -> StarMapping:
    """Per source, each star rating translated to the reference source's scale. Sources with
    too few ratings to tell, and ignored ones, are left out (their stars are not used)."""
    by_source: dict[str, Counter[float]] = defaultdict(Counter)
    for source, stars in ratings:
        by_source[source][stars] += 1
    reference = by_source.get(cfg.reference_source)
    if not reference:
        return {}
    ref_mid = mid_percentiles(reference)
    points = [(0.0, min(reference))]
    points += [(share, stars) for stars, share in sorted(ref_mid.items())]
    points += [(1.0, max(reference))]

    def to_reference(share: float) -> float:
        for (p0, r0), (p1, r1) in pairwise(points):
            if share <= p1:
                return r0 if p1 == p0 else r0 + (r1 - r0) * (share - p0) / (p1 - p0)
        return points[-1][1]  # pragma: no cover  (share <= 1.0 always matches)

    mapping: StarMapping = {}
    for source, counts in by_source.items():
        if source in cfg.ignored_sources or sum(counts.values()) < cfg.min_source_ratings:
            continue
        mapping[source] = {
            stars: round(to_reference(share), 4) for stars, share in mid_percentiles(counts).items()
        }
    return mapping


def stars_to_score(stars: float) -> float:
    return (stars - 1) / 4 * 100


def raw_satisfaction(
    ratings: Iterable[tuple[str, float]], mapping: StarMapping
) -> tuple[float | None, int]:
    """Mean mapped rating as 0-100 and how many ratings counted."""
    mapped = [mapping[s][r] for s, r in ratings if s in mapping and r in mapping[s]]
    if not mapped:
        return None, 0
    return stars_to_score(statistics.fmean(mapped)), len(mapped)


def shrink(value: float, n: int, prior: float, k: float) -> float:
    """Bayesian average: with n observations against a prior worth k observations."""
    return (n * value + k * prior) / (n + k)
