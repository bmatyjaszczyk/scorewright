from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from scorewright.scoring.config import ScoringConfig, load_config
from scorewright.storage.db import connect
from scorewright.storage.migrate import apply_pending
from tests.factories import EXAMPLE_CONFIG


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = connect(":memory:")
    apply_pending(c)
    yield c
    c.close()


@pytest.fixture
def file_db(tmp_path: Path) -> Path:
    path = tmp_path / "data.db"
    c = connect(path)
    apply_pending(c)
    c.close()
    return path


@pytest.fixture(scope="session")
def config() -> ScoringConfig:
    return load_config(EXAMPLE_CONFIG)
