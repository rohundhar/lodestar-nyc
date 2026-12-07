"""Install a database file made by `export-db` as this machine's database.

Order matters, so that nothing is lost whichever step fails:

1. copy the file into a staging file beside the target, with SQLite's backup API (which
   also reads a raw WAL database correctly, sidecars and all), and check the copy;
2. take the worker lock, so no pipeline run or job is writing while the file changes;
3. move the current database and its -wal/-shm aside as `<name>.bak-<timestamp>`;
4. rename the staged copy into place, then open it once so the current schema's
   CREATE TABLE IF NOT EXISTS adds any table the exporting machine's version lacked.

The other half is `db_export.py`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from . import config
from .models import NYC_TZ, DatabaseCopy
from .store import open_store
from .worker import acquire_lock, release_lock

# A file without these is not a RentSearch database, whatever its extension says.
REQUIRED_TABLES = {"listings", "enriched"}
SIDECARS = ("-wal", "-shm")


def _stage(source: Path, staging: Path) -> None:
    """Copy `source` to `staging` as one self-contained file, or raise ValueError."""
    try:
        # A plain connection, as in db_export: mode=ro cannot open a WAL database whose
        # -shm is absent. Nothing here writes to the source's contents.
        src = sqlite3.connect(source)
        try:
            src.execute("PRAGMA busy_timeout = 10000")
            dst = sqlite3.connect(staging)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode = DELETE")
                status = dst.execute("PRAGMA integrity_check").fetchone()[0]
                tables = {
                    row[0]
                    for row in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            finally:
                dst.close()
        finally:
            src.close()
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"{source} is not a readable SQLite database ({exc})") from exc
    if status != "ok":
        raise ValueError(f"{source} failed SQLite's integrity check: {status}")
    missing = REQUIRED_TABLES - tables
    if missing:
        raise ValueError(
            f"{source} is not a RentSearch database (no {', '.join(sorted(missing))} table)"
        )


def _move_aside(target: Path, stamp: str) -> Path | None:
    """Rename the database and its sidecars to `<name>.bak-<stamp>[-wal|-shm]`.

    Moving the three together keeps the backup openable with its unmerged writes.
    """
    if not target.exists():
        return None
    backup = target.with_name(f"{target.name}.bak-{stamp}")
    target.replace(backup)
    for suffix in SIDECARS:
        sidecar = Path(f"{target}{suffix}")
        if sidecar.exists():
            sidecar.replace(Path(f"{backup}{suffix}"))
    return backup


def _restore(backup: Path, target: Path) -> None:
    backup.replace(target)
    for suffix in SIDECARS:
        sidecar = Path(f"{backup}{suffix}")
        if sidecar.exists():
            sidecar.replace(Path(f"{target}{suffix}"))


def import_db(source: Path | str) -> DatabaseCopy:
    """Replace the configured database with `source`, keeping the old one as a backup.

    Raises FileNotFoundError for a missing file, ValueError for one that is not a sound
    RentSearch database, and RuntimeError while a worker holds the lock. In every one of
    those cases the current database is untouched.
    """
    src = Path(source).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"no file at {src}")
    target = config.paths().db
    if src == target.resolve():
        raise ValueError(f"{src} is already the live database")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(target.name + ".importing")
    staging.unlink(missing_ok=True)
    try:
        _stage(src, staging)

        lock = acquire_lock()
        if lock is None:
            raise RuntimeError(
                "the worker is running, and could write mid-import. Stop it first:\n"
                "  ./launchd/install.sh uninstall   (or Ctrl-C a `make worker`)"
            )
        try:
            stamp = datetime.now(NYC_TZ).strftime("%Y%m%d-%H%M%S")
            backup = _move_aside(target, stamp)
            try:
                staging.replace(target)
            except BaseException:
                if backup is not None:
                    _restore(backup, target)
                raise
            with open_store(target) as store:  # applies the current schema; sets WAL
                listings = store.db.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
        finally:
            release_lock(lock)
    finally:
        staging.unlink(missing_ok=True)

    return DatabaseCopy(
        path=str(target),
        listings=listings,
        size_bytes=target.stat().st_size,
        backup=str(backup) if backup else None,
    )
