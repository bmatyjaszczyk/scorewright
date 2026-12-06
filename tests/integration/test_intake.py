"""Batch validation and exactly-once storage."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from scorewright.intake.schema import Batch
from scorewright.intake.service import (
    BatchConflictError,
    ConflictingRecordsError,
    FutureTimestampError,
    UnknownProductError,
    accept,
    content_hash,
)
from scorewright.storage import repository as repo
from tests.factories import LABEL, ROOT, T0, batch, price, product, review


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608


# --- schema -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parts", "message"),
    [
        ({}, "empty batch"),
        ({"products": [product("p1"), product("p1")]}, "duplicate product id"),
        ({"prices": [price(), price()]}, "duplicate price"),
        ({"reviews": [review(), review()]}, "duplicate review"),
        ({"prices": [price(value="1.999")]}, "decimal places"),
        ({"prices": [price(value="-1")]}, "greater than 0"),
        ({"prices": [{**price(), "in_stock": True, "price": None}]}, "cannot be in stock"),
        ({"prices": [{**price(), "currency": "EUR"}]}, "GBP"),
        ({"prices": [{**price(), "observed_at": "2026-12-01T06:00:00"}]}, "timezone"),
        ({"reviews": [review(stars=6)]}, "less than or equal to 5"),
        ({"prices": [{**price(), "observed_at": "0001-01-01T00:30:00+01:00"}]}, "outside"),
        ({"prices": [{**price(), "observed_at": "2199-01-01T00:00:00+00:00"}]}, "outside"),
        ({"products": [product(category="Not A Slug")]}, "pattern"),
        ({"products": [{**product(), "colour": "red"}]}, "Extra inputs"),
    ],
)
def test_schema_rejects(parts: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        batch(**parts)


def test_price_is_held_in_pence() -> None:
    incoming = batch(prices=[price(value="12.30")])
    assert incoming.prices[0].price_pence == 1230


def test_hash_is_of_the_meaning_not_the_spelling() -> None:
    a = Batch.model_validate_json(
        '{"batch_id": "b1", "source": "feed", "submitted_at": "2026-12-01T06:00:00+00:00",'
        ' "prices": [{"product_id": "p1", "seller": "shop", "price": "10.00", "in_stock": true,'
        ' "observed_at": "2026-12-01T06:00:00Z"}]}'
    )
    b = Batch.model_validate_json(  # keys shuffled, another offset, another scale, spacing
        '{ "prices": [ { "in_stock": true, "observed_at": "2026-12-01T07:00:00+01:00",'
        ' "price": "10.0", "seller": "shop", "product_id": "p1" } ],'
        ' "submitted_at": "2026-12-01T08:00:00+02:00", "source": "feed", "batch_id": "b1" }'
    )
    assert content_hash(a) == content_hash(b)
    changed = Batch.model_validate({**a.model_dump(), "source": "other"})
    assert content_hash(changed) != content_hash(a)


# --- service ------------------------------------------------------------------------


def test_accept_stores_everything(conn: sqlite3.Connection) -> None:
    incoming = batch(
        products=[product("p1"), product("p2", ingredients=None)],
        prices=[price("p1"), price("p2", value=None)],
        reviews=[review("p1", "r1", efficacy=1, side_effect="none")],
    )
    result = accept(conn, incoming, T0)
    assert not result.replayed
    assert result.report == {
        "products_saved": 2,
        "products_skipped_older": 0,
        "prices_stored": 2,
        "prices_already_stored": 0,
        "reviews_stored": 1,
        "reviews_already_stored": 0,
    }
    assert [p.id for p in repo.list_products(conn)] == ["p1", "p2"]
    assert repo.reviews_by_product(conn)["p1"][0].efficacy == 1


def test_same_batch_twice_writes_once(conn: sqlite3.Connection) -> None:
    incoming = batch(products=[product()], prices=[price()])
    first = accept(conn, incoming, T0)
    second = accept(conn, incoming, T0 + timedelta(hours=1))
    assert second.replayed
    assert second.report == first.report
    assert count(conn, "price_observations") == 1
    assert count(conn, "batches") == 1


def test_reused_id_with_other_content_is_refused(conn: sqlite3.Connection) -> None:
    accept(conn, batch(products=[product()]), T0)
    with pytest.raises(BatchConflictError, match="different content"):
        accept(conn, batch(products=[product(name="Renamed")]), T0)


def test_readings_sent_again_in_a_new_batch_are_skipped(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price()], reviews=[review()]), T0)
    result = accept(conn, batch("b2", prices=[price()], reviews=[review()]), T0)
    assert result.report["prices_already_stored"] == 1
    assert result.report["reviews_already_stored"] == 1
    assert count(conn, "price_observations") == 1


def test_a_reading_contradicting_a_stored_one_refuses_the_batch(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], prices=[price()]), T0)
    with pytest.raises(ConflictingRecordsError, match="1 price readings"):
        accept(conn, batch("b2", prices=[price(value="99.00")]), T0)
    assert count(conn, "batches") == 1


def test_a_review_contradicting_a_stored_one_refuses_the_batch(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product()], reviews=[review(stars=5)]), T0)
    with pytest.raises(ConflictingRecordsError, match="1 reviews"):
        accept(conn, batch("b2", reviews=[review(stars=1)]), T0)


@pytest.mark.parametrize("field", ["observed_at", "submitted_at"])
def test_timestamps_after_receipt_are_refused(conn: sqlite3.Connection, field: str) -> None:
    future = (T0 + timedelta(hours=1)).isoformat()
    parts: dict[str, Any] = {"products": [product()], "prices": [price()]}
    if field == "observed_at":
        parts["prices"] = [{**price(), "observed_at": future}]
    else:
        parts["submitted_at"] = future
    with pytest.raises(FutureTimestampError):
        accept(conn, batch(**parts), T0)
    assert count(conn, "batches") == 0


def test_small_clock_skew_is_tolerated(conn: sqlite3.Connection) -> None:
    ahead = T0 + timedelta(minutes=5)
    incoming = batch(products=[product()], prices=[price(at=ahead)], submitted_at=ahead.isoformat())
    assert accept(conn, incoming, T0).report["prices_stored"] == 1


def test_unknown_product_refuses_the_whole_batch(conn: sqlite3.Connection) -> None:
    incoming = batch(products=[product("p1")], prices=[price("p1"), price("ghost")])
    with pytest.raises(UnknownProductError, match="ghost"):
        accept(conn, incoming, T0)
    assert count(conn, "products") == 0
    assert count(conn, "batches") == 0


def test_products_are_patched(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product(name="Old", ingredients=LABEL)]), T0)
    accept(conn, batch("b2", products=[product(name="New")]), T0)
    stored = repo.get_product(conn, "p1")
    assert stored is not None
    assert stored.name == "New"
    assert stored.ingredients is not None
    assert stored.ingredients[0].per_day == 200


def test_an_explicit_null_clears(conn: sqlite3.Connection) -> None:
    accept(conn, batch("b1", products=[product(ingredients=LABEL)]), T0)
    accept(conn, batch("b2", products=[product(ingredients=None)]), T0)
    stored = repo.get_product(conn, "p1")
    assert stored is not None
    assert stored.ingredients is None


def test_an_older_batch_does_not_overwrite_a_newer_one(conn: sqlite3.Connection) -> None:
    accept(conn, batch("new", products=[product(name="New")]), T0)
    earlier = (T0 - timedelta(hours=1)).isoformat()
    late = batch("old", products=[product(name="Old")], submitted_at=earlier)
    assert accept(conn, late, T0).report["products_skipped_older"] == 1
    stored = repo.get_product(conn, "p1")
    assert stored is not None
    assert stored.name == "New"


def test_large_reference_lists_are_chunked(conn: sqlite3.Connection) -> None:
    ids = [f"p{i}" for i in range(1200)]
    accept(conn, batch("b1", products=[product(i) for i in ids]), T0)
    assert repo.existing_product_ids(conn, [*ids, "ghost"]) == set(ids)


def test_the_readme_example_batch_is_valid() -> None:
    example = Batch.model_validate_json((ROOT / "examples" / "batch.json").read_bytes())
    assert example.prices[0].price_pence == 1199
