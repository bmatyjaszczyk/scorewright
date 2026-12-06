"""Schema migrations: numbered SQL files, applied once, in order, each in its own transaction.

The checksum of every applied file is recorded, so editing a migration after it ran is
caught instead of leaving databases that disagree about their schema.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from scorewright.storage.db import transaction
from scorewright.timeutil import to_iso, utcnow

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = _NAME.match(path.name)
        if not match:
            raise MigrationError(f"badly named migration: {path.name}")
        found.append(Migration(int(match[1]), path.name, path.read_text(encoding="utf-8")))
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f"migrations must be numbered 1..n without gaps: {versions}")
    return found


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
        " checksum TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )


def _verified(conn: sqlite3.Connection, migrations: list[Migration]) -> set[int]:
    """Versions applied, after checking they are all known and unedited."""
    _ensure_table(conn)
    applied = {
        row["version"]: row["checksum"]
        for row in conn.execute("SELECT version, checksum FROM schema_migrations")
    }
    known = {m.version: m for m in migrations}
    unknown = sorted(set(applied) - set(known))
    if unknown:
        raise MigrationError(f"database has migrations this release does not know: {unknown}")
    for version, checksum in applied.items():
        if known[version].checksum != checksum:
            raise MigrationError(f"migration {known[version].name} changed after it was applied")
    return set(applied)


def check(conn: sqlite3.Connection) -> None:
    """Refuse a database that is not at exactly this release's schema."""
    migrations = discover()
    applied = _verified(conn, migrations)
    pending = [m.name for m in migrations if m.version not in applied]
    if pending:
        raise MigrationError(f"database needs migrations {pending}: run `scorewright init`")


def apply_pending(conn: sqlite3.Connection, migrations: list[Migration] | None = None) -> list[int]:
    """Apply missing migrations; return the versions applied."""
    migrations = discover() if migrations is None else migrations
    applied = _verified(conn, migrations)
    done = []
    for migration in migrations:
        if migration.version in applied:
            continue
        with transaction(conn):
            for statement in _statements(migration.sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
                " VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, migration.checksum, to_iso(utcnow())),
            )
        done.append(migration.version)
    return done


def _statements(sql: str) -> list[str]:
    """Split a migration into statements. executescript() would commit on its own and break
    the one-transaction-per-migration rule, so statements run one by one."""
    statements, current = [], ""
    for line in sql.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            if stripped := current.strip():
                statements.append(stripped)
            current = ""
    if current.strip() and not all(
        part.strip().startswith("--") for part in current.strip().splitlines()
    ):
        raise MigrationError(f"unterminated statement: {current.strip()[:80]}")
    return statements
