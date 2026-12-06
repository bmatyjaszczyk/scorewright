"""HTTP API: batch intake and product reads."""

from __future__ import annotations

import hmac
import sqlite3
from collections.abc import Callable, Iterator
from http import HTTPStatus
from importlib.metadata import version
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from scorewright.export.site import offer_json, summary_json
from scorewright.intake.schema import Batch
from scorewright.intake.service import (
    BatchConflictError,
    ConflictingRecordsError,
    FutureTimestampError,
    UnknownProductError,
    accept,
)
from scorewright.llm.summaries import publishable
from scorewright.storage import repository as repo
from scorewright.storage.db import snapshot
from scorewright.timeutil import utcnow


def _db(request: Request) -> Iterator[sqlite3.Connection]:
    conn: sqlite3.Connection = request.app.state.connect()
    try:
        yield conn
    finally:
        conn.close()


def _require_key(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> None:
    expected: str | None = request.app.state.api_key
    # compare bytes: compare_digest raises on non-ASCII str
    if (
        expected is None
        or x_api_key is None
        or not hmac.compare_digest(x_api_key.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(HTTPStatus.UNAUTHORIZED, "missing or wrong API key")


Conn = Annotated[sqlite3.Connection, Depends(_db)]


def create_app(connect: Callable[[], sqlite3.Connection], api_key: str | None) -> FastAPI:
    """With api_key None every write is refused."""
    app = FastAPI(title="scorewright", version=version("scorewright"))
    app.state.connect = connect
    app.state.api_key = api_key

    @app.exception_handler(sqlite3.OperationalError)
    def database_busy(_request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise exc
        return JSONResponse(
            {"detail": "database busy, retry shortly"},
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            headers={"Retry-After": "5"},
        )

    @app.get("/healthz")
    def healthz(conn: Conn) -> dict[str, str]:
        conn.execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.post(
        "/v1/batches",
        status_code=HTTPStatus.CREATED,
        dependencies=[Depends(_require_key)],
        responses={
            200: {"description": "already received; nothing written"},
            409: {"description": "id reused, or records contradict stored ones"},
            422: {"description": "invalid, unknown product, or dated in the future"},
            503: {"description": "database busy"},
        },
    )
    def post_batch(batch: Batch, conn: Conn, response: Response) -> dict[str, Any]:
        try:
            result = accept(conn, batch, utcnow())
        except (BatchConflictError, ConflictingRecordsError) as exc:
            raise HTTPException(HTTPStatus.CONFLICT, str(exc)) from exc
        except (UnknownProductError, FutureTimestampError) as exc:
            raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
        if result.replayed:
            response.status_code = HTTPStatus.OK
        return {"batch_id": result.batch_id, "replayed": result.replayed, "report": result.report}

    @app.get("/v1/batches/{batch_id}")
    def get_batch(batch_id: str, conn: Conn) -> dict[str, Any]:
        stored = repo.get_batch(conn, batch_id)
        if stored is None:
            raise HTTPException(HTTPStatus.NOT_FOUND, "no such batch")
        return {
            "batch_id": stored.batch_id,
            "source": stored.source,
            "received_at": stored.received_at,
            "report": stored.report,
        }

    @app.get("/v1/products/{product_id}")
    def get_product(product_id: str, conn: Conn) -> dict[str, Any]:
        with snapshot(conn):
            product = repo.get_product(conn, product_id)
            if product is None:
                raise HTTPException(HTTPStatus.NOT_FOUND, "no such product")
            stored = repo.scores(conn, product_id).get(product_id)
            summary = publishable(conn, product_id).get(product_id)
            prices = repo.current_prices(conn, product_id)
        return {
            "id": product.id,
            "name": product.name,
            "brand": product.brand,
            "category": product.category,
            "score": None
            if stored is None
            else {
                "overall": stored.score.overall,
                "complete": stored.score.complete,
                "components": stored.score.components,
                "breakdown": stored.score.breakdown,
                "profile_version": stored.score.profile_version,
            },
            "offers": [offer_json(o) for _, o in sorted(prices.items())],
            "summary": summary_json(summary),
        }

    return app
