"""Price per day of use against the category median, on a log scale."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta

from scorewright.domain import CurrentPrice, Product
from scorewright.money import format_pence
from scorewright.scoring.config import PriceConfig


def days_per_pack(product: Product, cfg: PriceConfig) -> tuple[float | None, str]:
    """How many days one pack lasts at the label dose, or None and why not."""
    if not product.units_per_pack or not product.units_per_day:
        return None, "pack size or daily dose unknown"
    days = product.units_per_pack / product.units_per_day
    low, high = cfg.days_per_pack
    if not low <= days <= high:
        return None, f"{days:.0f} days per pack is implausible"
    return days, ""


def cost_per_day(
    product: Product, offers: Sequence[CurrentPrice], cfg: PriceConfig, now: datetime
) -> tuple[float | None, str]:
    """Lowest fresh in-stock price divided by the days a pack lasts (pence a day)."""
    days, why = days_per_pack(product, cfg)
    if days is None:
        return None, why
    max_age = timedelta(days=cfg.max_age_days)
    fresh = [
        o.price_pence
        for o in offers
        if o.in_stock and o.price_pence is not None and now - o.observed_at <= max_age
    ]
    if not fresh:
        return None, "no fresh in-stock price"
    if max(fresh) / min(fresh) >= cfg.max_seller_spread:
        return None, "sellers disagree on the price"
    return min(fresh) / days, f"{format_pence(min(fresh))} / {days:.0f} days"


def price_score(cost: float, median: float, cfg: PriceConfig) -> float:
    """median_score at the category median, half_price_score at half of it,
    double_price_score at twice it; clamped to [min_score, 100]."""
    ratio = cost / median
    if ratio <= 1:
        score = cfg.median_score + (cfg.half_price_score - cfg.median_score) * math.log2(1 / ratio)
    else:
        score = cfg.median_score - (cfg.median_score - cfg.double_price_score) * math.log2(ratio)
    return min(max(score, cfg.min_score), 100.0)
