"""Score a whole catalogue deterministically.

Each component is 0-100 or missing. A missing component is left out and the remaining
weights rescaled; without review evidence (satisfaction or efficacy) there is no overall
score. Category means and price medians come from the catalogue, so pass every product.
"""

from __future__ import annotations

import hashlib
import json
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime

from scorewright.domain import Breakdown, CurrentPrice, Product, Review, Score
from scorewright.scoring.certifications import certification_score
from scorewright.scoring.composition import composition_score
from scorewright.scoring.config import COMPONENTS, ReviewComponent, ScoringConfig
from scorewright.scoring.price import cost_per_day, price_score
from scorewright.scoring.reviews import raw_efficacy, raw_side_effects, stretch
from scorewright.scoring.satisfaction import raw_satisfaction, shrink, star_mapping

Raw = tuple[float | None, int]  # (value, number of observations)
REVIEW_EVIDENCE = ("satisfaction", "efficacy")
_MISSING: dict[ReviewComponent, str] = {
    "satisfaction": "no star ratings",
    "efficacy": "no reviews say whether it works",
    "side_effects": "no reviews tagged for side effects",
}


@dataclass(frozen=True, slots=True)
class ProductInputs:
    product: Product
    reviews: tuple[Review, ...]
    offers: tuple[CurrentPrice, ...]


@dataclass(frozen=True, slots=True)
class _Catalogue:
    """What a product's score depends on beyond its own inputs."""

    raw: dict[str, dict[str, Raw]]
    priors: dict[str, dict[str, float]]
    costs: dict[str, tuple[float | None, str]]
    medians: dict[str, float]


def gather(
    products: Sequence[Product],
    reviews: Mapping[str, Sequence[Review]],
    offers: Mapping[str, Sequence[CurrentPrice]],
) -> list[ProductInputs]:
    return [
        ProductInputs(p, tuple(reviews.get(p.id, ())), tuple(offers.get(p.id, ())))
        for p in products
    ]


def score_catalogue(
    catalogue: Sequence[ProductInputs], cfg: ScoringConfig, now: datetime
) -> dict[str, Score]:
    # unknown verticals are skipped and kept out of means and medians
    catalogue = [i for i in catalogue if i.product.vertical in cfg.verticals]
    mapping = star_mapping(((r.source, r.stars) for i in catalogue for r in i.reviews), cfg.ratings)
    raw = {
        "satisfaction": {
            i.product.id: raw_satisfaction(((r.source, r.stars) for r in i.reviews), mapping)
            for i in catalogue
        },
        "efficacy": {i.product.id: raw_efficacy(i.reviews) for i in catalogue},
        "side_effects": {i.product.id: raw_side_effects(i.reviews) for i in catalogue},
    }
    costs = {i.product.id: cost_per_day(i.product, i.offers, cfg.price, now) for i in catalogue}
    context = _Catalogue(
        raw=raw,
        priors={name: _category_means(catalogue, values) for name, values in raw.items()},
        costs=costs,
        medians=_medians(catalogue, costs, cfg.price.min_products),
    )
    return {i.product.id: _score_product(i.product, cfg, context) for i in catalogue}


def _score_product(p: Product, cfg: ScoringConfig, ctx: _Catalogue) -> Score:
    components: dict[str, float | None] = dict.fromkeys(COMPONENTS)
    breakdown: dict[str, Breakdown] = {}

    for name, missing in _MISSING.items():
        value, n = ctx.raw[name][p.id]
        if value is None:
            breakdown[name] = {"missing": missing}
            continue
        prior = ctx.priors[name][p.category]
        shrunk = shrink(value, n, prior, cfg.shrink_k)
        factor = cfg.reviews.stretch.get(name)
        components[name] = shrunk if factor is None else stretch(shrunk, factor)
        breakdown[name] = {
            "count": n,
            "own": round(value, 1),
            "category": round(prior, 1),
            "shrunk": round(shrunk, 1),
        }

    comp, comp_why = composition_score(
        p.category, p.ingredients, cfg.composition, for_children=p.for_children
    )
    components["composition"] = comp
    breakdown["composition"] = comp_why

    cost, cost_why = ctx.costs[p.id]
    median = ctx.medians.get(p.category)
    if cost is not None and median is not None:
        components["price"] = price_score(cost, median, cfg.price)
        breakdown["price"] = {
            "pence_per_day": round(cost, 2),
            "category_median": round(median, 2),
            "from": cost_why,
        }
    else:
        breakdown["price"] = {"missing": cost_why if cost is None else "too few priced products"}

    weights = cfg.verticals[p.vertical].weights_for(p.category)
    if weights.get("certifications"):
        components["certifications"], breakdown["certifications"] = certification_score(
            p, cfg.certifications
        )

    clamped = {c: None if v is None else min(100.0, max(0.0, v)) for c, v in components.items()}
    used = {c: w for c, w in weights.items() if w > 0 and clamped.get(c) is not None}
    overall = None
    breakdown["weights_used"] = {}
    if any(c in used for c in REVIEW_EVIDENCE):
        total = sum(used.values())
        overall = round(sum((clamped[c] or 0.0) * w for c, w in used.items()) / total, 1)
        breakdown["weights_used"] = {c: round(w / total, 3) for c, w in used.items()}

    # where a composition table applies, a product without a label is ranked after the
    # complete ones instead of gaining from the gap
    needs_composition = weights.get("composition", 0) > 0 and not comp_why.get("no_table")
    return Score(
        overall=overall,
        components={c: None if v is None else round(v, 1) for c, v in clamped.items()},
        breakdown=breakdown,
        profile_version=cfg.version,
        missing_required=("composition",) if needs_composition and comp is None else (),
    )


def unscorable(catalogue: Sequence[ProductInputs], cfg: ScoringConfig) -> list[str]:
    return sorted(i.product.id for i in catalogue if i.product.vertical not in cfg.verticals)


def inputs_hash(item: ProductInputs, cfg: ScoringConfig) -> str:
    """Hash of the product's own inputs and the whole profile. When a score changes but this
    does not, the change came from the rest of the catalogue."""
    payload = {
        "product": asdict(item.product),
        "reviews": sorted(json.dumps(asdict(r), sort_keys=True) for r in item.reviews),
        "offers": sorted(json.dumps(asdict(o), sort_keys=True, default=str) for o in item.offers),
        "profile": cfg.fingerprint,
    }
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def rank(scores: Mapping[str, Score], products: Sequence[Product]) -> dict[str, list[str]]:
    """Product ids per category: complete scores, then incomplete, then unscored; ties by id."""
    by_category: dict[str, list[str]] = defaultdict(list)
    for p in products:
        by_category[p.category].append(p.id)

    def key(pid: str) -> tuple[int, float, str]:
        s = scores.get(pid)
        if s is None or s.overall is None:
            return (2, 0.0, pid)
        return (0 if s.complete else 1, -s.overall, pid)

    return {c: sorted(ids, key=key) for c, ids in sorted(by_category.items())}


def _category_means(catalogue: Sequence[ProductInputs], raw: Mapping[str, Raw]) -> dict[str, float]:
    """Weighted by observations: a product with 300 reviews counts 300 times."""
    rows: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for i in catalogue:
        value, n = raw[i.product.id]
        if value is not None:
            rows[i.product.category].append((value, n))
    return {c: sum(v * n for v, n in r) / sum(n for _, n in r) for c, r in rows.items()}


def _medians(
    catalogue: Sequence[ProductInputs],
    costs: Mapping[str, tuple[float | None, str]],
    min_products: int,
) -> dict[str, float]:
    priced: dict[str, list[float]] = defaultdict(list)
    for i in catalogue:
        cost = costs[i.product.id][0]
        if cost is not None:
            priced[i.product.category].append(cost)
    return {c: statistics.median(v) for c, v in priced.items() if len(v) >= min_products}
