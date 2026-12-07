"""Moving to another machine, end to end: laptop -> export file -> desktop.

`test_db_transfer.py` checks each command's rules. This file checks the promise the
two make together: after `export-db` on one machine and `import-db` on another, the app
shows exactly what it showed before, and the machine you exported from is not altered
in any way -- not a row, and not a byte of its database files.

Every test runs on throwaway workspaces, except `test_rehearse_moving_a_real_database`,
which runs only when asked to (`make test-transfer`) and only reads the real database.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from rentsearch import api, config
from rentsearch.db_export import export_db
from rentsearch.db_import import import_db
from rentsearch.demo import build
from rentsearch.models import NYC_TZ, RawAlert
from rentsearch.store import Store, open_store
from tests.conftest import sample_listing, sample_source

REPO = config.repo_root()
SIDECARS = ("-wal", "-shm")


# ---------- helpers ----------


class Machines:
    """Two workspaces standing in for the laptop and the desktop's fresh clone."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.monkeypatch = monkeypatch
        self.laptop = self._workspace(tmp_path / "laptop")
        self.desktop = self._workspace(tmp_path / "desktop")
        self.carried = tmp_path / "usb-stick"  # where the export travels between them
        self.carried.mkdir()

    @staticmethod
    def _workspace(root: Path) -> Path:
        (root / "data").mkdir(parents=True)
        (root / "config.yaml").write_text((REPO / "config.yaml").read_text())
        return root

    @staticmethod
    def db(workspace: Path) -> Path:
        return workspace / "data" / "rentsearch.db"

    def env(self, workspace: Path) -> dict[str, str]:
        return {"RENTSEARCH_ROOT": str(workspace), "RENTSEARCH_DB": str(self.db(workspace))}

    def use(self, workspace: Path) -> Path:
        """Point config (and so the CLI, the store and the API) at one workspace."""
        for name, value in self.env(workspace).items():
            self.monkeypatch.setenv(name, value)
        config.paths.cache_clear()
        config.load_config.cache_clear()
        return self.db(workspace)


@pytest.fixture
def machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Machines]:
    yield Machines(tmp_path, monkeypatch)
    config.paths.cache_clear()
    config.load_config.cache_clear()


def _connect(path: Path) -> sqlite3.Connection:
    """A reader that cannot alter the files it reads.

    A plain connection that is the last to close checkpoints the WAL into the main file,
    which changes its bytes; mode=ro cannot open a WAL database lacking its -shm. This
    is the same pairing export-db and import-db use.
    """
    db = sqlite3.connect(path)
    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    return db


def contents(path: Path) -> dict[str, list[tuple]]:
    """Every row of every table, in a stable order."""
    db = _connect(path)
    try:
        tables = [
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {t: sorted(db.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr) for t in tables}
    finally:
        db.close()


def fingerprint(path: Path) -> dict[str, str | None]:
    """sha256 of the database file and its -wal: everything that holds data.

    -shm is left out on purpose: it is a shared-memory index that every reader updates,
    including the dashboard, and holds no rows.
    """
    out: dict[str, str | None] = {}
    for suffix in ("", "-wal"):
        part = Path(f"{path}{suffix}")
        out[part.name] = hashlib.sha256(part.read_bytes()).hexdigest() if part.exists() else None
    return out


def leave_writes_in_the_wal(path: Path, *listing_ids: str) -> None:
    """A database whose newest rows exist only in its -wal, and no connection open:
    the state a laptop is in after the worker and dashboard are stopped mid-day."""
    writer = Store(path)
    writer.db.execute("PRAGMA wal_autocheckpoint = 0")
    for listing_id in listing_ids:
        writer.save_listing(sample_listing(listing_id=listing_id))
    writer.db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    writer.close()
    assert Path(f"{path}-wal").stat().st_size > 0, "setup: rows must still be in the WAL"


def a_full_laptop(path: Path) -> None:
    """The demo database, plus the tables it leaves empty -- the alert log and the
    caches -- filled the way a pipeline run fills them. Every table then has rows."""
    build(path)
    with open_store(path) as store:
        for e in store.all_enriched():
            location = e.listing.location
            store.resolve_building_key(location)  # address_aliases
            store.save_geocode(location.formatted_address, location)
            if e.building:
                store.save_building_scan(e.building)
            if e.environment:
                store.save_environment_scan(e.environment)
            for commute in e.commutes:
                store.save_commute(e.listing.building_key, commute)
        store.save_alert(
            RawAlert(
                message_id="<a@streeteasy.com>",
                source=sample_source(),
                fetched_from="inbox",
                received_at=datetime(2026, 12, 1, 6, 0, tzinfo=NYC_TZ),
                subject="3 new listings",
                html="<html><body>305 W 98th St $3,400</body></html>",
            )
        )


def dashboard_view() -> dict:
    """What the dashboard reads, through the same api.py calls its pages make."""
    rows = api.list_listings()
    return {
        "rows": [r.model_dump(mode="json") for r in rows],
        "details": {
            r.listing_id: api.get_listing(r.listing_id).model_dump(mode="json") for r in rows
        },
        "maps": {
            r.listing_id: (m.model_dump(mode="json") if (m := api.listing_map(r.listing_id)) else None)
            for r in rows
        },
        "filters": api.filter_options().model_dump(mode="json"),
        "destinations": [d.model_dump(mode="json") for d in api.list_destinations()],
        "latest_run": (run.model_dump(mode="json") if (run := api.latest_run()) else None),
        "runs": [r.model_dump(mode="json") for r in api.recent_runs()],
        "jobs": [j.model_dump(mode="json") for j in api.list_jobs()],
    }


# ---------- nothing is lost ----------


def test_every_row_of_every_table_arrives(machines: Machines):
    laptop_db = machines.use(machines.laptop)
    a_full_laptop(laptop_db)
    before = contents(laptop_db)
    empty = [table for table, rows in before.items() if not rows]
    assert not empty, f"setup: every table should hold rows, but these are empty: {empty}"

    copy = export_db(machines.carried)
    machines.use(machines.desktop)
    import_db(copy.path)

    assert contents(machines.db(machines.desktop)) == before


def test_the_dashboard_shows_the_same_thing_after_the_move(machines: Machines):
    a_full_laptop(machines.use(machines.laptop))
    on_laptop = dashboard_view()
    assert len(on_laptop["rows"]) == 8, "setup: the demo database has 8 listings"

    copy = export_db(machines.carried)
    machines.use(machines.desktop)
    import_db(copy.path)

    assert dashboard_view() == on_laptop


def test_rows_still_in_the_laptops_wal_reach_the_desktop(machines: Machines):
    laptop_db = machines.use(machines.laptop)
    leave_writes_in_the_wal(laptop_db, "older", "newest")

    copy = export_db(machines.carried)
    machines.use(machines.desktop)
    import_db(copy.path)

    ids = [r[0] for r in contents(machines.db(machines.desktop))["listings"]]
    assert sorted(ids) == ["newest", "older"]


# ---------- nothing on the laptop is altered ----------


def test_export_leaves_the_laptops_database_files_byte_for_byte_unchanged(machines: Machines):
    """With no other connection open, a plain reader closing would checkpoint the WAL
    into the main file. No row would be lost, but the files would change."""
    laptop_db = machines.use(machines.laptop)
    leave_writes_in_the_wal(laptop_db, "a", "b")
    before = fingerprint(laptop_db)

    export_db(machines.carried)

    assert fingerprint(laptop_db) == before


def test_import_leaves_the_file_it_reads_unchanged(machines: Machines):
    """Even a raw database copied by hand, -wal and all, is only read."""
    raw = machines.carried / "copied-by-hand.db"
    leave_writes_in_the_wal(raw, "a", "b")
    before = fingerprint(raw)

    machines.use(machines.desktop)
    copy = import_db(raw)

    assert fingerprint(raw) == before
    assert copy.listings == 2, "and the rows in its -wal still arrive"


def test_exporting_twice_gives_the_same_data(machines: Machines):
    a_full_laptop(machines.use(machines.laptop))
    first = export_db(machines.carried / "first.db")
    second = export_db(machines.carried / "second.db")
    assert contents(Path(first.path)) == contents(Path(second.path))


# ---------- safe while the worker runs ----------


def test_an_export_during_writes_is_a_consistent_snapshot(machines: Machines):
    """The worker may commit mid-export. Each of its commits here adds ten rows, so a
    snapshot that caught half a transaction would hold a count that is not a multiple
    of ten."""
    laptop_db = machines.use(machines.laptop)
    Store(laptop_db).close()  # create the schema
    stop = threading.Event()
    committed = threading.Event()

    def worker() -> None:
        db = sqlite3.connect(laptop_db)
        db.execute("PRAGMA busy_timeout = 10000")
        batch = 0
        while not stop.is_set():
            with db:  # one transaction
                db.executemany(
                    "INSERT INTO geocode_cache (query, data_json, created_at) VALUES (?,?,?)",
                    [(f"q{batch}-{i}", "{}", "2026-12-06T00:00:00-05:00") for i in range(10)],
                )
            batch += 1
            committed.set()
        db.close()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert committed.wait(10), "setup: the writer never committed"
        counts = []
        for n in range(5):
            copy = export_db(machines.carried / f"during-{n}.db")
            with sqlite3.connect(copy.path) as db:
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                counts.append(db.execute("SELECT COUNT(*) FROM geocode_cache").fetchone()[0])
    finally:
        stop.set()
        thread.join(10)

    assert all(c % 10 == 0 for c in counts), f"a torn snapshot: {counts}"
    assert counts[-1] > 0


# ---------- the commands as you type them ----------


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=REPO, env=os.environ | env, capture_output=True, text=True, timeout=120
    )


@pytest.mark.skipif(not shutil.which("uv"), reason="the wrapper runs through uv")
def test_the_rentsearch_wrapper_moves_a_database(machines: Machines):
    build(machines.db(machines.laptop))
    out = machines.carried / "laptop.db"

    exported = _run(["./rentsearch", "export-db", "-o", str(out)], machines.env(machines.laptop))
    assert exported.returncode == 0, exported.stderr
    assert "exported 8 listing(s)" in exported.stdout

    imported = _run(["./rentsearch", "import-db", str(out)], machines.env(machines.desktop))
    assert imported.returncode == 0, imported.stderr
    assert "imported 8 listing(s)" in imported.stdout

    assert contents(machines.db(machines.desktop)) == contents(machines.db(machines.laptop))


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_the_make_shortcuts(machines: Machines):
    build(machines.db(machines.laptop))
    out = machines.carried / "laptop.db"
    assert _run(["./rentsearch", "export-db", "-o", str(out)],
                machines.env(machines.laptop)).returncode == 0

    usage = _run(["make", "-s", "import-db"], machines.env(machines.desktop))
    assert usage.returncode == 2
    assert "usage: make import-db FILE=" in usage.stderr
    assert not machines.db(machines.desktop).exists()

    done = _run(["make", "-s", "import-db", f"FILE={out}"], machines.env(machines.desktop))
    assert done.returncode == 0, done.stderr
    assert "imported 8 listing(s)" in done.stdout


# ---------- a rehearsal on the real database ----------

REAL_SOURCE = os.environ.get("RENTSEARCH_TRANSFER_SOURCE")


@pytest.mark.skipif(
    not REAL_SOURCE,
    reason="opt-in: `make test-transfer` rehearses a move of data/rentsearch.db",
)
def test_rehearse_moving_a_real_database(machines: Machines):
    """Export the real database, import it into a throwaway desktop, and compare.

    Read-only towards the real file: fingerprints are taken before and after. Safe with
    the worker and dashboard running; if the worker finishes a job mid-test, the
    comparison fails honestly (the data really did change) and a rerun passes.
    """
    source = Path(REAL_SOURCE)
    source = source if source.is_absolute() else REPO / source
    assert source.is_file(), f"no database at {source}"
    before_files = fingerprint(source)
    before_rows = contents(source)

    # The laptop workspace keeps the worker lock and .env away from the real ones; only
    # the database path points at the real file.
    machines.use(machines.laptop)
    machines.monkeypatch.setenv("RENTSEARCH_DB", str(source))
    config.paths.cache_clear()
    on_laptop = dashboard_view()
    copy = export_db(machines.carried)

    machines.use(machines.desktop)
    import_db(copy.path)

    assert contents(machines.db(machines.desktop)) == before_rows
    assert dashboard_view() == on_laptop
    assert fingerprint(source) == before_files, "the real database was altered"
    print(
        f"\nrehearsed: {len(before_rows['listings'])} listings, "
        f"{sum(len(rows) for rows in before_rows.values())} rows in {len(before_rows)} tables"
    )
