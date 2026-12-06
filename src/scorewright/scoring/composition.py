"""Composition from a confirmed label, against the reference tables in the profile.

Single-nutrient categories: the form of the nutrient and its daily dose against the band
and the official upper level, weighted by `form_share`. Coverage categories (multivitamins):
the share of listed nutrients that reach a meaningful part of the NRV, minus a penalty for
each nutrient above its upper level. No confirmed label, no score.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Sequence

from scorewright.domain import Breakdown, Ingredient
from scorewright.scoring.config import CompositionConfig, CoverageRule, Nutrient, SingleRule

AT_UPPER = 80.0  # above the band, at the official upper level
FLOOR = 20.0
SLOPE_OVER_LIMIT = 60.0  # points lost per 100% over the limit
_PARTS = re.compile(r"[,+&/;]|\band\b|\bwith\b")


def form_score(
    nutrient: Nutrient, compound: str | None, cfg: CompositionConfig
) -> tuple[float, str]:
    """A mix without the split ("bisglycinate + oxide") counts as the average of its parts;
    a part the table does not rate scores `unrated_form`."""
    compound = (compound or "").strip()
    if not compound:
        return cfg.form_not_stated, "form not stated on the label"
    scores, names = [], []
    for part in (p.strip() for p in _PARTS.split(compound)):
        if not part:
            continue
        matched = [
            name
            for name, form in nutrient.forms.items()
            if any(re.search(p, part, re.IGNORECASE) for p in form.patterns)
        ]
        if matched:
            scores.append(statistics.fmean(nutrient.forms[m].score for m in matched))
            names.append("/".join(matched))
        else:
            scores.append(cfg.unrated_form)
            names.append(f"{part} (unrated)")
    return statistics.fmean(scores), ", ".join(dict.fromkeys(names))


def dose_score(nutrient: Nutrient, per_day: float) -> tuple[float, str]:
    """100 within the band, proportionally less below it, down to AT_UPPER at the upper
    level, and down from there (or from the band, without an upper level) to FLOOR."""
    unit = nutrient.unit
    low, high = nutrient.good_from, nutrient.good_to
    if per_day < low:
        return FLOOR + (100 - FLOOR) * per_day / low, f"below {low:g} {unit} a day"
    if high is None:
        return 100.0, f"from {low:g} {unit} a day"
    if per_day <= high:
        return 100.0, f"within {low:g}-{high:g} {unit} a day"
    upper = nutrient.upper
    if upper is not None and per_day <= upper.value:
        share = (per_day - high) / (upper.value - high)  # upper.value > high here
        why = f"above {high:g} {unit} a day, within the {upper.value:g} {unit} upper level"
        return 100 - (100 - AT_UPPER) * share, why
    if upper is not None:
        start, limit = (AT_UPPER if upper.value > high else 100.0), upper.value
        why = f"above the {limit:g} {unit} upper level ({upper.source})"
    else:
        start, limit = 100.0, high
        why = f"above {high:g} {unit} a day"
    return max(FLOOR, start - SLOPE_OVER_LIMIT * (per_day / limit - 1)), why


def single_nutrient(
    name: str, ingredients: Sequence[Ingredient], cfg: CompositionConfig
) -> tuple[float | None, Breakdown]:
    nutrient = cfg.nutrients[name]
    rows = [i for i in ingredients if i.nutrient == name]
    if not rows:
        return None, {"missing": f"no {name} on the label"}
    if any(i.per_day is None or i.unit != nutrient.unit for i in rows):
        return None, {"missing": f"daily {name} amount not known in {nutrient.unit}"}
    total = sum(i.per_day or 0.0 for i in rows)
    dose, dose_why = dose_score(nutrient, total)
    out: Breakdown = {
        "nutrient": name,
        "per_day": round(total, 2),
        "unit": nutrient.unit,
        "dose": round(dose, 1),
        "dose_why": dose_why,
    }
    if nutrient.form_share == 0:
        return dose, {**out, "form_why": "forms not compared"}
    compounds = " + ".join(dict.fromkeys(i.compound or "" for i in rows)).strip(" +")
    form, form_why = form_score(nutrient, compounds, cfg)
    score = nutrient.form_share * form + (1 - nutrient.form_share) * dose
    return score, {**out, "form": round(form, 1), "form_why": form_why}


def coverage(
    rule: CoverageRule, ingredients: Sequence[Ingredient], cfg: CompositionConfig
) -> tuple[float | None, Breakdown]:
    amounts: dict[str, float] = {}
    for i in ingredients:
        nutrient = cfg.nutrients.get(i.nutrient)
        if nutrient and i.per_day is not None and i.unit == nutrient.unit:
            amounts[i.nutrient] = amounts.get(i.nutrient, 0.0) + i.per_day
    if not amounts:
        return None, {"missing": "no daily amounts on the label"}
    covered = [
        n
        for n in rule.covered
        if amounts.get(n, 0.0) >= rule.significant_share * (cfg.nutrients[n].nrv or 0.0)
    ]
    above = sorted(
        n
        for n, amount in amounts.items()
        if (upper := cfg.nutrients[n].upper) is not None and amount > upper.value
    )
    share = 100 * len(covered) / len(rule.covered)
    return max(0.0, share - rule.upper_penalty * len(above)), {
        "covered": len(covered),
        "of": len(rule.covered),
        "above_upper": above,
    }


def composition_score(
    category: str,
    ingredients: Sequence[Ingredient] | None,
    cfg: CompositionConfig,
    *,
    for_children: bool = False,
) -> tuple[float | None, Breakdown]:
    rule = cfg.categories.get(category)
    if rule is None:
        return None, {"missing": "no composition table for this category", "no_table": True}
    if for_children:
        return None, {"missing": "children's product: the tables are for adults", "no_table": True}
    if ingredients is None:
        return None, {"missing": "no confirmed label"}
    if isinstance(rule, SingleRule):
        return single_nutrient(rule.nutrient, ingredients, cfg)
    return coverage(rule, ingredients, cfg)
