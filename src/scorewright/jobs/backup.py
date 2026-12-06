"""Online backups with SQLite's backup API, integrity-checked, then renamed into place."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

SUFFIX = ".db"


class BackupError(RuntimeError):
    pass


def backup(db_path: Path, backups_dir: Path, now: datetime, keep: int = 14) -> Path:
    if keep < 1:
        raise ValueError("keep must be at least 1")
    backups_dir.mkdir(parents=True, exist_ok=True)
    dest = backups_dir / f"{now:%Y%m%dT%H%M%S%fZ}{SUFFIX}"
    partial = dest.with_name(dest.name + ".partial")
    try:
        with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(partial)) as dst:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise BackupError(f"backup failed its integrity check: {check}")
        partial.replace(dest)
    except sqlite3.Error as exc:
        raise BackupError(f"backup failed: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
    prune(backups_dir, keep)
    return dest


def prune(backups_dir: Path, keep: int) -> None:
    """Delete all but the newest `keep` backups (names sort by time)."""
    for path in sorted(backups_dir.glob(f"*{SUFFIX}"))[:-keep]:
        path.unlink()
