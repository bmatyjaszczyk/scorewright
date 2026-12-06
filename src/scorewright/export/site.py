"""Write rankings.json and a static HTML report from one snapshot, each file atomically."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader

from scorewright.domain import CurrentPrice, Product, Score
from scorewright.llm.summaries import publishable
from scorewright.money import format_pence
from scorewright.scoring.engine import rank
from scorewright.storage import repository as repo
from scorewright.storage.db import snapshot
from scorewright.timeutil import to_iso


def offer_json(offer: CurrentPrice) -> dict[str, Any]:
    return {
        "seller": offer.seller,
        "price": None if offer.price_pence is None else format_pence(offer.price_pence),
        "in_stock": offer.in_stock,
        "observed_at": offer.observed_at.isoformat(),
    }


def summary_json(summary: repo.StoredSummary | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "text": summary.summary,
        "pros": summary.pros,
        "cons": summary.cons,
        "best_for": summary.best_for,
    }


def export(conn: sqlite3.Connection, out_dir: Path, now: datetime) -> dict[str, int]:
    with snapshot(conn):
        products = {p.id: p for p in repo.list_products(conn)}
        scores = {pid: s.score for pid, s in repo.scores(conn).items()}
        summaries = publishable(conn)
        offers = repo.offers_by_product(conn)
    categories = [
        {
            "category": category,
            "products": [
                _entry(position, products[pid], scores.get(pid), offers, summaries)
                for position, pid in enumerate(ids, start=1)
            ],
        }
        for category, ids in rank(scores, list(products.values())).items()
    ]
    data = {"generated_at": to_iso(now), "categories": categories}
    env = Environment(
        loader=PackageLoader("scorewright.export", "templates"),
        autoescape=True,
        keep_trailing_newline=True,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic(out_dir / "rankings.json", json.dumps(data, indent=2, sort_keys=True))
    _write_atomic(out_dir / "index.html", env.get_template("report.html.j2").render(data=data))
    return {"categories": len(categories), "products": len(products)}


def _entry(
    position: int,
    product: Product,
    score: Score | None,
    offers: dict[str, list[CurrentPrice]],
    summaries: dict[str, repo.StoredSummary],
) -> dict[str, Any]:
    return {
        "position": position,
        "id": product.id,
        "name": product.name,
        "brand": product.brand,
        "overall": None if score is None else score.overall,
        "complete": bool(score and score.complete),
        "components": {} if score is None else score.components,
        "offers": [offer_json(o) for o in offers.get(product.id, [])],
        "summary": summary_json(summaries.get(product.id)),
    }


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
