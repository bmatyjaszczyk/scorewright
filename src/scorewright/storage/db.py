"""SQLite connections and transactions.

Connections run in autocommit mode; writes go through `transaction()`, which takes the write
lock up front (BEGIN IMMEDIATE) so writers queue on busy_timeout instead of failing on a lock
upgrade.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

BUSY_TIMEOUT_MS = 10_000


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """All or nothing: commit when the block ends, roll back when it raises."""
    if conn.in_transaction:
        raise RuntimeError("nested transaction: the caller already holds one")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        # SQLite may already have rolled back (I/O error, disk full); a failed COMMIT has not
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def snapshot(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Several reads from one consistent WAL snapshot."""
    if conn.in_transaction:
        raise RuntimeError("nested transaction: the caller already holds one")
    conn.execute("BEGIN DEFERRED")
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # BEGIN alone takes none
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
