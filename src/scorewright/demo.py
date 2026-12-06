"""Turn the example catalogue into three timestamped batches that exercise the price rules.

    day 1   first prices for every offer
    day 2   one price more than doubles (held as suspicious), one offer goes out of stock
    day 3   the doubled price is read again (confirmed), the offer is back, and a reading
            from before day 2 arrives late (stale, ignored)

Timestamps are relative to `now`, so the prices are fresh whenever the demo runs, and batch
ids include it, so the demo can run again on the same data directory.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from scorewright.intake.schema import Batch, ProductIn

SWING = ("mg-003", "marketplace", "12.99")  # 5.99 -> 12.99: +117%
OUT_OF_STOCK = ("mv-002", "marketplace")
LATE = ("mg-001", "marketplace", "15.99")


def batches(catalogue: dict[str, Any], now: datetime) -> list[Batch]:
    products = catalogue["products"]
    day1, day2, day3 = (
        now - timedelta(hours=36),
        now - timedelta(hours=24),
        now - timedelta(hours=1),
    )

    def prices(at: datetime, overrides: dict[tuple[str, str], str | None]) -> list[dict[str, Any]]:
        rows = []
        for p in products:
            for seller, price in sorted(p["prices"].items()):
                value = overrides.get((p["id"], seller), price)
                rows.append(
                    {
                        "product_id": p["id"],
                        "seller": seller,
                        "observed_at": at.isoformat(),
                        "price": value,
                        "in_stock": value is not None,
                    }
                )
        return rows

    first = {
        "batch_id": f"demo-{now:%Y%m%dT%H%M%S%f}-1",
        "source": "demo-feed",
        "submitted_at": day1.isoformat(),
        "products": [_product(p) for p in products],
        "reviews": [r for p in products for r in _reviews(p)],
        "prices": prices(day1, {}),
    }
    second = {
        "batch_id": f"demo-{now:%Y%m%dT%H%M%S%f}-2",
        "source": "demo-feed",
        "submitted_at": day2.isoformat(),
        "prices": prices(day2, {SWING[:2]: SWING[2], OUT_OF_STOCK: None}),
    }
    late = {
        "product_id": LATE[0],
        "seller": LATE[1],
        "observed_at": (day2 - timedelta(hours=2)).isoformat(),
        "price": LATE[2],
        "in_stock": True,
    }
    third = {
        "batch_id": f"demo-{now:%Y%m%dT%H%M%S%f}-3",
        "source": "demo-feed",
        "submitted_at": day3.isoformat(),
        "prices": [*prices(day3, {SWING[:2]: SWING[2]}), late],
    }
    return [Batch.model_validate(b) for b in (first, second, third)]


def _product(p: dict[str, Any]) -> dict[str, Any]:
    return {k: p[k] for k in ProductIn.model_fields}


def _reviews(p: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand star counts into reviews. Efficacy and side-effect tags go on the marketplace
    reviews, best stars first; excerpts become the first reviews' text."""
    out: list[dict[str, Any]] = []
    for source, counts in sorted(p["ratings"].items()):
        n = 0
        for stars in range(5, 0, -1):
            for _ in range(counts[stars - 1]):
                n += 1
                out.append(
                    {
                        "product_id": p["id"],
                        "source": source,
                        "source_review_id": f"{p['id']}-{source}-{n}",
                        "stars": stars,
                    }
                )
    tagged = [r for r in out if r["source"] == "marketplace"]
    works, mixed, none = p["efficacy"]
    efficacy = [1] * works + [0] * mixed + [-1] * none
    effects = ["serious"] * p["side_effects"].get("serious", 0)
    effects += ["mild"] * p["side_effects"].get("mild", 0)
    for i, review in enumerate(tagged):
        if i < len(efficacy):
            review["efficacy"] = efficacy[i]
        review["side_effect"] = "none"
    # side effects go to the lowest-starred reviews
    for review, effect in zip(reversed(tagged), effects, strict=False):
        review["side_effect"] = effect
    for review, text in zip(out, p["excerpts"], strict=False):
        review["body"] = text
    return out
