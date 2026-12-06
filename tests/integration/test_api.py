"""The HTTP API."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scorewright import cli
from scorewright.api import create_app
from scorewright.storage.db import connect
from tests.factories import demo_batch, settings_for

KEY = {"X-API-Key": "secret"}
BODY = demo_batch()
FIRST_PRICE = BODY["prices"][0]
NEW_ID = {"batch_id": "b2", "products": [], "reviews": []}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    settings = settings_for(tmp_path)
    cli.init_db(settings)
    return settings.db_path


@pytest.fixture
def api(db: Path) -> TestClient:
    return TestClient(create_app(lambda: connect(db), api_key="secret"))


def test_a_batch_is_stored_once(api: TestClient) -> None:
    first = api.post("/v1/batches", json=BODY, headers=KEY)
    assert first.status_code == 201
    assert first.json()["report"]["products_saved"] == 12
    again = api.post("/v1/batches", json=BODY, headers=KEY)
    assert again.status_code == 200
    assert again.json()["replayed"] is True
    assert api.get(f"/v1/batches/{BODY['batch_id']}").json()["report"] == first.json()["report"]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param({**BODY, "products": BODY["products"][:1]}, 409, id="id-reused"),
        pytest.param(
            {**BODY, **NEW_ID, "prices": [{**FIRST_PRICE, "price": "0.01"}]},
            409,
            id="contradicting-reading",
        ),
        pytest.param(
            {**BODY, **NEW_ID, "prices": [{**FIRST_PRICE, "product_id": "ghost"}]},
            422,
            id="unknown-product",
        ),
        pytest.param(
            {**BODY, **NEW_ID, "prices": [{**FIRST_PRICE, "observed_at": "2099-01-01T00:00:00Z"}]},
            422,
            id="future",
        ),
        pytest.param({"batch_id": "x"}, 422, id="invalid"),
    ],
)
def test_refusals(api: TestClient, body: dict[str, Any], status: int) -> None:
    api.post("/v1/batches", json=BODY, headers=KEY)
    assert api.post("/v1/batches", json=body, headers=KEY).status_code == status


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"X-API-Key": "wrong"}, id="wrong"),
        pytest.param([(b"X-API-Key", "sécret".encode())], id="non-ascii"),
    ],
)
def test_writes_need_the_key(api: TestClient, headers: Any) -> None:
    assert api.post("/v1/batches", json=BODY, headers=headers).status_code == 401


def test_without_a_configured_key_the_api_is_read_only(db: Path) -> None:
    client = TestClient(create_app(lambda: connect(db), api_key=None))
    assert client.post("/v1/batches", json=BODY, headers={"X-API-Key": ""}).status_code == 401
    assert client.get("/healthz").json() == {"status": "ok"}


def test_a_busy_database_is_a_503(db: Path) -> None:
    def impatient() -> sqlite3.Connection:
        conn = connect(db)
        conn.execute("PRAGMA busy_timeout = 0")
        return conn

    holder = connect(db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        client = TestClient(create_app(impatient, api_key="secret"))
        response = client.post("/v1/batches", json=BODY, headers=KEY)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"


def test_reads(api: TestClient) -> None:
    api.post("/v1/batches", json=BODY, headers=KEY)
    product = api.get("/v1/products/mg-001").json()
    assert product["name"] == "Magnesium Glycinate 120 Capsules"
    assert product["score"] is None
    assert product["offers"] == []  # prices not decided yet
    assert api.get("/v1/products/nope").status_code == 404
    assert api.get("/v1/batches/nope").status_code == 404


def test_scores_and_summaries_after_a_run(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    assert cli.run_demo(settings) == 0
    client = TestClient(create_app(lambda: connect(settings.db_path), api_key=None))
    product = client.get("/v1/products/mg-003").json()
    assert product["score"]["overall"] is not None
    [offer] = product["offers"]
    assert (offer["seller"], offer["price"], offer["in_stock"]) == ("marketplace", "£12.99", True)
    assert product["summary"]["pros"]
