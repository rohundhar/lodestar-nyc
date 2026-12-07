"""Write the database to one self-contained file, to carry to another machine.

The live database runs in WAL mode, so recent writes sit in `rentsearch.db-wal` until a
checkpoint merges them. Copying `rentsearch.db` alone silently drops them, and copying
it while the worker writes can tear a page. SQLite's online backup reads one consistent
snapshot instead, and is safe with the worker and the dashboard running.

The copy is switched out of WAL mode, so the single `.db` file is the whole database.
Its other half is `db_import.py`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from . import config
from .models import NYC_TZ, DatabaseCopy


def export_db(dest: Path | str | None = None) -> DatabaseCopy:
    """Snapshot the configured database to `dest` (default: data/exports/<timestamp>.db).

    Raises FileNotFoundError if there is no database yet, FileExistsError rather than
    overwrite an existing `dest`, and sqlite3.DatabaseError if the copy fails its
    integrity check (in which case nothing is left at `dest`).
    """
    source = config.paths().db
    if not source.exists():
        raise FileNotFoundError(f"no database at {source}; nothing to export")

    if dest is None:
        stamp = datetime.now(NYC_TZ).strftime("%Y%m%d-%H%M%S")
        target = config.paths().data / "exports" / f"rentsearch-{stamp}.db"
    else:
        target = Path(dest).expanduser()
        if target.is_dir():
            target = target / f"rentsearch-{datetime.now(NYC_TZ):%Y%m%d-%H%M%S}.db"
    target = target.resolve()
    if target == source.resolve():
        raise ValueError("the export target is the live database itself")
    if target.exists():
        raise FileExistsError(f"{target} already exists; choose another path")
    target.parent.mkdir(parents=True, exist_ok=True)

    # Written beside the target and renamed into place, so an interrupted export never
    # leaves a file that looks finished.
    staging = target.with_name(target.name + ".partial")
    staging.unlink(missing_ok=True)
    try:
        # A plain connection, not mode=ro: a read-only connection cannot open a WAL
        # database whose -shm file is absent, as it is after a clean shutdown. Nothing
        # here writes to the source.
        src = sqlite3.connect(source)
        try:
            src.execute("PRAGMA busy_timeout = 10000")
            dst = sqlite3.connect(staging)
            try:
                src.backup(dst)  # pages=-1: one step, one consistent read transaction
                dst.execute("PRAGMA journal_mode = DELETE")
                dst.execute("VACUUM")
                status = dst.execute("PRAGMA integrity_check").fetchone()[0]
                if status != "ok":
                    raise sqlite3.DatabaseError(f"the exported copy failed its check: {status}")
                listings = dst.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
            finally:
                dst.close()
        finally:
            src.close()
        staging.replace(target)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise

    return DatabaseCopy(path=str(target), listings=listings, size_bytes=target.stat().st_size)
