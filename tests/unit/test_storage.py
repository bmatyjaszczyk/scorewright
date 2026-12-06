"""Connections, transactions and migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from scorewright.storage.db import connect, snapshot, transaction
from scorewright.storage.migrate import Migration, MigrationError, apply_pending, discover


@pytest.fixture
def raw() -> Iterator[sqlite3.Connection]:
    """An in-memory database without the schema."""
    c = connect(":memory:")
    yield c
    c.close()


def test_file_databases_use_wal(file_db: Path) -> None:
    conn = connect(file_db)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


# --- transactions -------------------------------------------------------------------


def test_a_transaction_rolls_back_on_error(raw: sqlite3.Connection) -> None:
    raw.execute("CREATE TABLE t (x INTEGER)")

    def insert_then_fail() -> None:
        with transaction(raw):
            raw.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        insert_then_fail()
    assert raw.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    with transaction(raw):
        raw.execute("INSERT INTO t VALUES (1)")
    assert raw.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def test_transactions_and_snapshots_do_not_nest(raw: sqlite3.Connection) -> None:
    with transaction(raw):
        with pytest.raises(RuntimeError, match="nested"), transaction(raw):
            pass  # pragma: no cover
        with pytest.raises(RuntimeError, match="nested"), snapshot(raw):
            pass  # pragma: no cover


def test_a_failed_commit_is_rolled_back(file_db: Path) -> None:
    conn = connect(file_db)

    def orphan() -> None:
        with transaction(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")  # the check moves to COMMIT
            conn.execute(
                "INSERT INTO reviews (product_id, source, source_review_id, stars, batch_id)"
                " VALUES ('ghost', 's', 'r', 5, 'nobatch')"
            )

    with pytest.raises(sqlite3.IntegrityError):
        orphan()
    assert not conn.in_transaction
    conn.close()


def test_rollback_after_sqlite_rolled_back_keeps_the_real_error(raw: sqlite3.Connection) -> None:
    class OriginalError(Exception):
        pass

    def fails_after_sqlite_rolled_back() -> None:
        with transaction(raw):
            raw.execute("ROLLBACK")  # as SQLite does itself on I/O errors
            raise OriginalError

    with pytest.raises(OriginalError):
        fails_after_sqlite_rolled_back()


def test_a_snapshot_does_not_see_later_commits(file_db: Path) -> None:
    reader, writer = connect(file_db), connect(file_db)
    with snapshot(reader):
        with transaction(writer):
            writer.execute("INSERT INTO batches VALUES ('b', 's', 'h', 't', '{}')")
        assert reader.execute("SELECT count(*) FROM batches").fetchone()[0] == 0
    assert reader.execute("SELECT count(*) FROM batches").fetchone()[0] == 1
    reader.close()
    writer.close()


# --- migrations ---------------------------------------------------------------------


def test_migrations_apply_once(raw: sqlite3.Connection) -> None:
    assert apply_pending(raw) == [1]
    assert apply_pending(raw) == []
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"batches", "products", "price_observations", "scores", "summaries"} <= tables


def test_edited_migration_is_caught(raw: sqlite3.Connection) -> None:
    original = discover()
    apply_pending(raw, original)
    edited = [Migration(m.version, m.name, m.sql + "\n-- edited") for m in original]
    with pytest.raises(MigrationError, match="changed after it was applied"):
        apply_pending(raw, edited)


def test_unknown_applied_migration_is_caught(raw: sqlite3.Connection) -> None:
    apply_pending(raw, [*discover(), Migration(2, "0002_x.sql", "CREATE TABLE x (a);")])
    with pytest.raises(MigrationError, match="does not know"):
        apply_pending(raw, discover())


def test_failed_migration_leaves_nothing_behind(raw: sqlite3.Connection) -> None:
    bad = Migration(1, "0001_bad.sql", "CREATE TABLE ok (a);\nCREATE TABLE ok (a);")
    with pytest.raises(sqlite3.OperationalError):
        apply_pending(raw, [bad])
    assert raw.execute("SELECT count(*) FROM sqlite_master WHERE name = 'ok'").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("files", "message"),
    [({"1_bad.sql": "SELECT 1;"}, "badly named"), ({"0002_a.sql": "SELECT 1;"}, "without gaps")],
)
def test_discover_checks_names(tmp_path: Path, files: dict[str, str], message: str) -> None:
    for name, sql in files.items():
        (tmp_path / name).write_text(sql)
    with pytest.raises(MigrationError, match=message):
        discover(tmp_path)


def test_unterminated_statement_is_refused(raw: sqlite3.Connection) -> None:
    with pytest.raises(MigrationError, match="unterminated"):
        apply_pending(raw, [Migration(1, "0001_a.sql", "CREATE TABLE a (x)")])
