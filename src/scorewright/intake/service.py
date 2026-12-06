"""Accept a batch exactly once, in one transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from scorewright.domain import Ingredient, PriceObservation, Product, Review
from scorewright.intake.schema import Batch, ProductIn
from scorewright.money import to_pence
from scorewright.storage import repository as repo
from scorewright.storage.db import transaction
from scorewright.storage.repository import Stored
from scorewright.timeutil import to_iso

MAX_CLOCK_SKEW = timedelta(minutes=15)


class BatchConflictError(Exception):
    """The batch id is taken by a batch with different content."""


class ConflictingRecordsError(Exception):
    """A record with this key is already stored with different content."""


class UnknownProductError(Exception):
    """A price or review refers to a product that is neither stored nor in the batch."""


class FutureTimestampError(Exception):
    """A timestamp after receipt; it would make every later real reading stale."""


@dataclass(frozen=True, slots=True)
class IntakeResult:
    batch_id: str
    replayed: bool  # already stored; nothing written
    report: dict[str, Any]


def content_hash(batch: Batch) -> str:
    """Hash of a canonical form: "10.0" and "10.00", or two UTC offsets, hash the same."""
    blob = json.dumps(_canonical(batch.model_dump()), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    if isinstance(value, Decimal):
        return to_pence(value)
    if isinstance(value, datetime):
        return to_iso(value)
    return value


def accept(conn: sqlite3.Connection, batch: Batch, received_at: datetime) -> IntakeResult:
    _refuse_future(batch, received_at)
    sha = content_hash(batch)
    with transaction(conn):
        stored = repo.get_batch(conn, batch.batch_id)
        if stored is not None:
            if stored.content_sha256 != sha:
                raise BatchConflictError(
                    f"batch {batch.batch_id} was already received with different content"
                )
            return IntakeResult(batch.batch_id, replayed=True, report=stored.report)

        referenced = {p.product_id for p in batch.prices} | {r.product_id for r in batch.reviews}
        known = {p.id for p in batch.products} | repo.existing_product_ids(conn, referenced)
        missing = sorted(referenced - known)
        if missing:
            raise UnknownProductError(f"unknown product ids: {', '.join(missing[:10])}")

        repo.insert_batch(conn, batch.batch_id, batch.source, sha, to_iso(received_at))
        report = _store(conn, batch, to_iso(received_at))
        repo.set_batch_report(conn, batch.batch_id, report)
    return IntakeResult(batch.batch_id, replayed=False, report=report)


def _refuse_future(batch: Batch, received_at: datetime) -> None:
    latest = received_at + MAX_CLOCK_SKEW
    future = [p for p in batch.prices if p.observed_at > latest]
    if batch.submitted_at > latest or future:
        raise FutureTimestampError(
            f"timestamps after the time of receipt ({to_iso(received_at)}): "
            + ", ".join(
                f"{p.product_id}@{p.seller} {p.observed_at.isoformat()}" for p in future[:5]
            )
        )


def _store(conn: sqlite3.Connection, batch: Batch, received_at: str) -> dict[str, int]:
    submitted_at = to_iso(batch.submitted_at)
    products = Counter(
        repo.save_product(
            conn,
            _to_product(p),
            p.model_fields_set,
            batch_id=batch.batch_id,
            submitted_at=submitted_at,
            updated_at=received_at,
        )
        for p in batch.products
    )
    prices = Counter(
        repo.insert_observation(
            conn,
            PriceObservation(p.product_id, p.seller, p.observed_at, p.price_pence, p.in_stock),
            batch.batch_id,
        )
        for p in batch.prices
    )
    reviews = Counter(
        repo.insert_review(
            conn,
            Review(r.product_id, r.source, r.stars, r.efficacy, r.side_effect, r.body),
            r.source_review_id,
            batch.batch_id,
        )
        for r in batch.reviews
    )
    if prices[Stored.CONFLICT] or reviews[Stored.CONFLICT]:
        raise ConflictingRecordsError(
            f"{prices[Stored.CONFLICT]} price readings and {reviews[Stored.CONFLICT]} reviews"
            " are already stored with different content"
        )
    return {
        "products_saved": products[Stored.NEW],
        "products_skipped_older": products[Stored.OLDER],
        "prices_stored": prices[Stored.NEW],
        "prices_already_stored": prices[Stored.SAME],
        "reviews_stored": reviews[Stored.NEW],
        "reviews_already_stored": reviews[Stored.SAME],
    }


def _to_product(p: ProductIn) -> Product:
    return Product(
        id=p.id,
        name=p.name,
        brand=p.brand,
        category=p.category,
        vertical=p.vertical,
        units_per_pack=p.units_per_pack,
        units_per_day=p.units_per_day,
        certifications=tuple(p.certifications),
        third_party_tested=p.third_party_tested,
        for_children=p.for_children,
        ingredients=None
        if p.ingredients is None
        else tuple(Ingredient(i.nutrient, i.compound, i.per_day, i.unit) for i in p.ingredients),
    )
