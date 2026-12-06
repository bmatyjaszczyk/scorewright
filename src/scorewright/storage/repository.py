"""Typed reads and writes of the data tables. Writers expect to run inside `transaction()`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from scorewright.domain import (
    CurrentPrice,
    Ingredient,
    PendingSwing,
    PriceObservation,
    Product,
    Review,
    Score,
)
from scorewright.timeutil import from_iso, to_iso


def _filtered(select: str, product_id: str | None) -> tuple[str, tuple[str, ...]]:
    if product_id is None:
        return select, ()
    return f"{select} WHERE product_id = ?", (product_id,)


# --- batches -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredBatch:
    batch_id: str
    source: str
    content_sha256: str
    received_at: str
    report: dict[str, Any]


def get_batch(conn: sqlite3.Connection, batch_id: str) -> StoredBatch | None:
    row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    return StoredBatch(
        batch_id=row["batch_id"],
        source=row["source"],
        content_sha256=row["content_sha256"],
        received_at=row["received_at"],
        report=json.loads(row["report"]),
    )


def insert_batch(
    conn: sqlite3.Connection, batch_id: str, source: str, sha256: str, received_at: str
) -> None:
    conn.execute(
        "INSERT INTO batches (batch_id, source, content_sha256, received_at, report)"
        " VALUES (?, ?, ?, ?, '{}')",
        (batch_id, source, sha256, received_at),
    )


def set_batch_report(conn: sqlite3.Connection, batch_id: str, report: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE batches SET report = ? WHERE batch_id = ?",
        (json.dumps(report, sort_keys=True), batch_id),
    )


# --- products ----------------------------------------------------------------------


class Stored(StrEnum):
    """What happened to one record of a batch."""

    NEW = "new"
    SAME = "same"  # identical record already stored
    CONFLICT = "conflict"  # same key, different content
    OLDER = "older"  # a newer batch already changed it


def _product_values(product: Product) -> dict[str, object]:
    ingredients = (
        None
        if product.ingredients is None
        else json.dumps(
            [
                {
                    "nutrient": i.nutrient,
                    "compound": i.compound,
                    "per_day": i.per_day,
                    "unit": i.unit,
                }
                for i in product.ingredients
            ]
        )
    )
    return {
        "name": product.name,
        "brand": product.brand,
        "category": product.category,
        "vertical": product.vertical,
        "units_per_pack": product.units_per_pack,
        "units_per_day": product.units_per_day,
        "certifications": json.dumps(list(product.certifications)),
        "third_party_tested": int(product.third_party_tested),
        "for_children": int(product.for_children),
        "ingredients": ingredients,
    }


def save_product(
    conn: sqlite3.Connection,
    product: Product,
    fields: Iterable[str],
    *,
    batch_id: str,
    submitted_at: str,
    updated_at: str,
) -> Stored:
    """Insert, or update only the given fields (an explicit null clears). A batch submitted
    before the one that last changed the product does not overwrite it."""
    values = _product_values(product)
    row = conn.execute("SELECT submitted_at FROM products WHERE id = ?", (product.id,)).fetchone()
    if row is not None and row["submitted_at"] > submitted_at:
        return Stored.OLDER
    if row is not None:
        values = {c: v for c, v in values.items() if c in set(fields)}
    values |= {"batch_id": batch_id, "submitted_at": submitted_at, "updated_at": updated_at}
    if row is None:
        columns = ["id", *values]
        marks = ", ".join("?" * len(columns))
        sql = f"INSERT INTO products ({', '.join(columns)}) VALUES ({marks})"  # noqa: S608
        conn.execute(sql, [product.id, *values.values()])
    else:
        sets = ", ".join(f"{c} = ?" for c in values)
        sql = f"UPDATE products SET {sets} WHERE id = ?"  # noqa: S608
        conn.execute(sql, [*values.values(), product.id])
    return Stored.NEW


def _product(row: sqlite3.Row) -> Product:
    raw = row["ingredients"]
    ingredients = (
        None
        if raw is None
        else tuple(
            Ingredient(i["nutrient"], i["compound"], i["per_day"], i["unit"])
            for i in json.loads(raw)
        )
    )
    return Product(
        id=row["id"],
        name=row["name"],
        brand=row["brand"],
        category=row["category"],
        vertical=row["vertical"],
        units_per_pack=row["units_per_pack"],
        units_per_day=row["units_per_day"],
        certifications=tuple(json.loads(row["certifications"])),
        third_party_tested=bool(row["third_party_tested"]),
        for_children=bool(row["for_children"]),
        ingredients=ingredients,
    )


def list_products(conn: sqlite3.Connection, product_id: str | None = None) -> list[Product]:
    if product_id is None:
        return [_product(r) for r in conn.execute("SELECT * FROM products ORDER BY id")]
    product = get_product(conn, product_id)
    return [] if product is None else [product]


def get_product(conn: sqlite3.Connection, product_id: str) -> Product | None:
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    return None if row is None else _product(row)


def existing_product_ids(conn: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    wanted = sorted(set(ids))
    found: set[str] = set()
    for start in range(0, len(wanted), 500):  # stay under SQLite's variable limit
        chunk = wanted[start : start + 500]
        marks = ",".join("?" * len(chunk))
        found.update(
            r["id"]
            for r in conn.execute(f"SELECT id FROM products WHERE id IN ({marks})", chunk)  # noqa: S608
        )
    return found


# --- reviews -----------------------------------------------------------------------


def insert_review(
    conn: sqlite3.Connection, review: Review, source_review_id: str, batch_id: str
) -> Stored:
    cursor = conn.execute(
        "INSERT INTO reviews (product_id, source, source_review_id, stars, efficacy,"
        " side_effect, body, batch_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (source, source_review_id) DO NOTHING",
        (
            review.product_id,
            review.source,
            source_review_id,
            review.stars,
            review.efficacy,
            review.side_effect,
            review.body,
            batch_id,
        ),
    )
    if cursor.rowcount == 1:
        return Stored.NEW
    stored = conn.execute(
        "SELECT product_id, stars, efficacy, side_effect, body FROM reviews"
        " WHERE source = ? AND source_review_id = ?",
        (review.source, source_review_id),
    ).fetchone()
    content = (review.product_id, review.stars, review.efficacy, review.side_effect, review.body)
    return Stored.SAME if tuple(stored) == content else Stored.CONFLICT


def reviews_by_product(
    conn: sqlite3.Connection, product_id: str | None = None
) -> dict[str, list[Review]]:
    sql, args = _filtered("SELECT * FROM reviews", product_id)
    out: dict[str, list[Review]] = {}
    for r in conn.execute(f"{sql} ORDER BY id", args):
        out.setdefault(r["product_id"], []).append(
            Review(
                product_id=r["product_id"],
                source=r["source"],
                stars=r["stars"],
                efficacy=r["efficacy"],
                side_effect=r["side_effect"],
                body=r["body"],
            )
        )
    return out


# --- prices ------------------------------------------------------------------------


def insert_observation(conn: sqlite3.Connection, obs: PriceObservation, batch_id: str) -> Stored:
    observed_at = to_iso(obs.observed_at)
    cursor = conn.execute(
        "INSERT INTO price_observations (product_id, seller, observed_at, price_pence,"
        " in_stock, batch_id) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (product_id, seller, observed_at) DO NOTHING",
        (obs.product_id, obs.seller, observed_at, obs.price_pence, int(obs.in_stock), batch_id),
    )
    if cursor.rowcount == 1:
        return Stored.NEW
    stored = conn.execute(
        "SELECT price_pence, in_stock FROM price_observations"
        " WHERE product_id = ? AND seller = ? AND observed_at = ?",
        (obs.product_id, obs.seller, observed_at),
    ).fetchone()
    same = (stored["price_pence"], bool(stored["in_stock"])) == (obs.price_pence, obs.in_stock)
    return Stored.SAME if same else Stored.CONFLICT


def _observation(row: sqlite3.Row) -> PriceObservation:
    return PriceObservation(
        id=row["id"],
        product_id=row["product_id"],
        seller=row["seller"],
        observed_at=from_iso(row["observed_at"]),
        price_pence=row["price_pence"],
        in_stock=bool(row["in_stock"]),
        source=row["source"],
    )


_OBSERVATIONS = "SELECT o.*, b.source FROM price_observations o JOIN batches b USING (batch_id)"


def undecided_observations(conn: sqlite3.Connection) -> list[PriceObservation]:
    """Oldest first."""
    return [
        _observation(r)
        for r in conn.execute(
            f"{_OBSERVATIONS} WHERE o.decision IS NULL ORDER BY o.observed_at, o.id"
        )
    ]


def decided_observations(conn: sqlite3.Connection) -> list[PriceObservation]:
    """In decision order (decision_seq, not decided_at: clocks can step back)."""
    return [
        _observation(r)
        for r in conn.execute(
            f"{_OBSERVATIONS} WHERE o.decision IS NOT NULL ORDER BY o.decision_seq"
        )
    ]


def record_decision(
    conn: sqlite3.Connection,
    observation_id: int,
    *,
    decision: str,
    reason: str,
    large_change: bool,
    decided_at: str,
    seq: int,
) -> None:
    cursor = conn.execute(
        "UPDATE price_observations SET decision = ?, reason = ?, large_change = ?,"
        " decided_at = ?, decision_seq = ? WHERE id = ? AND decision IS NULL",
        (decision, reason, int(large_change), decided_at, seq, observation_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"observation {observation_id} was already decided")


def last_decision_seq(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT coalesce(max(decision_seq), 0) FROM price_observations").fetchone()[0]
    )


def _current(row: sqlite3.Row) -> CurrentPrice:
    return CurrentPrice(
        product_id=row["product_id"],
        seller=row["seller"],
        price_pence=row["price_pence"],
        in_stock=bool(row["in_stock"]),
        observed_at=from_iso(row["observed_at"]),
    )


def current_prices(
    conn: sqlite3.Connection, product_id: str | None = None
) -> dict[tuple[str, str], CurrentPrice]:
    sql, args = _filtered("SELECT * FROM current_prices", product_id)
    return {(r["product_id"], r["seller"]): _current(r) for r in conn.execute(sql, args)}


def offers_by_product(conn: sqlite3.Connection) -> dict[str, list[CurrentPrice]]:
    offers: dict[str, list[CurrentPrice]] = {}
    for (pid, _seller), price in sorted(current_prices(conn).items()):
        offers.setdefault(pid, []).append(price)
    return offers


def save_current_price(conn: sqlite3.Connection, price: CurrentPrice, observation_id: int) -> None:
    conn.execute(
        "INSERT INTO current_prices (product_id, seller, price_pence, in_stock, observed_at,"
        " observation_id) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (product_id, seller) DO UPDATE SET price_pence = excluded.price_pence,"
        " in_stock = excluded.in_stock, observed_at = excluded.observed_at,"
        " observation_id = excluded.observation_id",
        (
            price.product_id,
            price.seller,
            price.price_pence,
            int(price.in_stock),
            to_iso(price.observed_at),
            observation_id,
        ),
    )


def pending_swings(conn: sqlite3.Connection) -> dict[tuple[str, str], PendingSwing]:
    return {
        (r["product_id"], r["seller"]): PendingSwing(
            product_id=r["product_id"],
            seller=r["seller"],
            price_pence=r["price_pence"],
            first_seen=from_iso(r["first_seen"]),
        )
        for r in conn.execute("SELECT * FROM pending_swings")
    }


def save_pending_swing(conn: sqlite3.Connection, swing: PendingSwing) -> None:
    conn.execute(
        "INSERT INTO pending_swings (product_id, seller, price_pence, first_seen)"
        " VALUES (?, ?, ?, ?) ON CONFLICT (product_id, seller) DO UPDATE SET"
        " price_pence = excluded.price_pence, first_seen = excluded.first_seen",
        (swing.product_id, swing.seller, swing.price_pence, to_iso(swing.first_seen)),
    )


def delete_pending_swing(conn: sqlite3.Connection, product_id: str, seller: str) -> None:
    conn.execute(
        "DELETE FROM pending_swings WHERE product_id = ? AND seller = ?", (product_id, seller)
    )


# --- scores ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredScore:
    score: Score
    inputs_sha256: str


def save_score(
    conn: sqlite3.Connection,
    product_id: str,
    score: Score,
    inputs_sha256: str,
    computed_at: str,
) -> None:
    conn.execute(
        "INSERT INTO scores (product_id, overall, components, breakdown, missing_required,"
        " profile_version, inputs_sha256, computed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (product_id) DO UPDATE SET overall = excluded.overall,"
        " components = excluded.components, breakdown = excluded.breakdown,"
        " missing_required = excluded.missing_required,"
        " profile_version = excluded.profile_version,"
        " inputs_sha256 = excluded.inputs_sha256, computed_at = excluded.computed_at",
        (
            product_id,
            score.overall,
            json.dumps(score.components, sort_keys=True),
            json.dumps(score.breakdown, sort_keys=True),
            json.dumps(list(score.missing_required)),
            score.profile_version,
            inputs_sha256,
            computed_at,
        ),
    )


def scores(conn: sqlite3.Connection, product_id: str | None = None) -> dict[str, StoredScore]:
    sql, args = _filtered("SELECT * FROM scores", product_id)
    return {
        r["product_id"]: StoredScore(
            score=Score(
                overall=r["overall"],
                components=json.loads(r["components"]),
                breakdown=json.loads(r["breakdown"]),
                profile_version=r["profile_version"],
                missing_required=tuple(json.loads(r["missing_required"])),
            ),
            inputs_sha256=r["inputs_sha256"],
        )
        for r in conn.execute(sql, args)
    }


# --- summaries ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredSummary:
    product_id: str
    inputs_sha256: str
    status: str
    summary: str
    pros: list[str]
    cons: list[str]
    best_for: str
    issues: list[str]
    model: str


def save_summary(conn: sqlite3.Connection, s: StoredSummary, created_at: str) -> None:
    conn.execute(
        "INSERT INTO summaries (product_id, inputs_sha256, status, summary, pros, cons,"
        " best_for, issues, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (product_id) DO UPDATE SET inputs_sha256 = excluded.inputs_sha256,"
        " status = excluded.status, summary = excluded.summary, pros = excluded.pros,"
        " cons = excluded.cons, best_for = excluded.best_for, issues = excluded.issues,"
        " model = excluded.model, created_at = excluded.created_at",
        (
            s.product_id,
            s.inputs_sha256,
            s.status,
            s.summary,
            json.dumps(s.pros),
            json.dumps(s.cons),
            s.best_for,
            json.dumps(s.issues),
            s.model,
            created_at,
        ),
    )


def summaries(conn: sqlite3.Connection, product_id: str | None = None) -> dict[str, StoredSummary]:
    sql, args = _filtered("SELECT * FROM summaries", product_id)
    return {
        r["product_id"]: StoredSummary(
            product_id=r["product_id"],
            inputs_sha256=r["inputs_sha256"],
            status=r["status"],
            summary=r["summary"],
            pros=json.loads(r["pros"]),
            cons=json.loads(r["cons"]),
            best_for=r["best_for"],
            issues=json.loads(r["issues"]),
            model=r["model"],
        )
        for r in conn.execute(sql, args)
    }
