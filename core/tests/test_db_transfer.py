"""export-db / import-db: moving the database to another machine without losing a row.

The failure these guard against is silent: copying `rentsearch.db` alone drops every
write still sitting in its -wal file, and the copy opens without complaint.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rentsearch import config, worker
from rentsearch.cli import main
from rentsearch.db_export import export_db
from rentsearch.db_import import import_db
from rentsearch.store import Store, open_store
from tests.conftest import sample_listing


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway workspace, so the worker lock is never the real one."""
    workspace = tmp_path / "root"
    (workspace / "data").mkdir(parents=True)
    (workspace / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(workspace))
    monkeypatch.setenv("RENTSEARCH_DB", str(workspace / "data" / "rentsearch.db"))
    config.paths.cache_clear()
    yield workspace
    config.paths.cache_clear()


def listing_ids(path: Path) -> list[str]:
    # A plain connection: a backup can carry a -wal without its -shm, which mode=ro
    # cannot open -- and replaying that -wal is exactly what some tests check.
    db = sqlite3.connect(path)
    try:
        return [r[0] for r in db.execute("SELECT listing_id FROM listings ORDER BY 1")]
    finally:
        db.close()


def seed(path: Path, *ids: str) -> None:
    with open_store(path) as store:
        for listing_id in ids:
            store.save_listing(sample_listing(listing_id=listing_id))


# ---------- export ----------


def test_export_includes_writes_still_in_the_wal(root: Path):
    live = config.paths().db
    writer = Store(live)
    writer.db.execute("PRAGMA wal_autocheckpoint = 0")  # keep every write in the -wal
    try:
        for listing_id in ("a", "b", "c"):
            writer.save_listing(sample_listing(listing_id=listing_id))
        assert Path(f"{live}-wal").stat().st_size > 0, "the setup must leave data in the WAL"

        copy = export_db(root / "out.db")  # while the writer is still open
    finally:
        writer.close()

    assert copy.listings == 3
    assert listing_ids(Path(copy.path)) == ["a", "b", "c"]


def test_the_export_is_one_self_contained_file(root: Path):
    seed(config.paths().db, "a")
    copy = export_db(root / "out.db")

    path = Path(copy.path)
    assert not Path(f"{path}-wal").exists()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert copy.size_bytes == path.stat().st_size


def test_export_defaults_to_data_exports(root: Path):
    seed(config.paths().db, "a")
    copy = export_db()
    assert Path(copy.path).parent == (root / "data" / "exports").resolve()
    assert Path(copy.path).name.startswith("rentsearch-")


def test_export_refuses_to_overwrite(root: Path):
    seed(config.paths().db, "a")
    (root / "out.db").write_text("something precious")
    with pytest.raises(FileExistsError):
        export_db(root / "out.db")
    assert (root / "out.db").read_text() == "something precious"


def test_export_without_a_database_says_so(root: Path):
    with pytest.raises(FileNotFoundError):
        export_db(root / "out.db")
    assert not (root / "out.db").exists()


# ---------- import ----------


def test_import_installs_the_file_and_keeps_the_old_database(root: Path):
    exported = root / "laptop.db"
    seed(exported, "from-laptop-1", "from-laptop-2")
    live = config.paths().db
    seed(live, "from-desktop")

    copy = import_db(exported)

    assert copy.listings == 2
    assert listing_ids(live) == ["from-laptop-1", "from-laptop-2"]
    assert copy.backup is not None
    assert listing_ids(Path(copy.backup)) == ["from-desktop"], "nothing is thrown away"


def test_the_backup_keeps_unmerged_wal_writes(root: Path):
    """The old -wal moves with the old .db, or the backup silently loses rows."""
    exported = root / "laptop.db"
    seed(exported, "x")
    live = config.paths().db
    writer = Store(live)
    writer.db.execute("PRAGMA wal_autocheckpoint = 0")
    writer.save_listing(sample_listing(listing_id="only-in-wal"))
    try:
        # sqlite would checkpoint on close; copy the files as a crash would leave them.
        snapshot = {s: Path(f"{live}{s}").read_bytes() for s in ("", "-wal")}
    finally:
        writer.close()
    for suffix, data in snapshot.items():
        Path(f"{live}{suffix}").write_bytes(data)
    Path(f"{live}-shm").unlink(missing_ok=True)

    copy = import_db(exported)

    assert listing_ids(Path(copy.backup)) == ["only-in-wal"]


def test_import_into_a_fresh_clone_needs_no_existing_database(root: Path):
    exported = root / "laptop.db"
    seed(exported, "a")
    copy = import_db(exported)
    assert copy.backup is None
    assert listing_ids(config.paths().db) == ["a"]


def test_import_adds_tables_an_older_export_lacked(root: Path):
    exported = root / "old.db"
    seed(exported, "a")
    with sqlite3.connect(exported) as db:
        db.execute("DROP TABLE neighborhood_aliases")

    import_db(exported)

    with Store(config.paths().db, readonly=True) as store:
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master")}
    assert "neighborhood_aliases" in tables


def test_an_export_round_trips(root: Path):
    seed(config.paths().db, "a", "b")
    copy = export_db(root / "out.db")
    config.paths().db.unlink()
    for suffix in ("-wal", "-shm"):
        Path(f"{config.paths().db}{suffix}").unlink(missing_ok=True)

    import_db(copy.path)

    assert listing_ids(config.paths().db) == ["a", "b"]


@pytest.mark.parametrize(
    "make_file, message",
    [
        (lambda p: p.write_text("not a database at all " * 100), "not a readable SQLite"),
        (lambda p: sqlite3.connect(p).execute("CREATE TABLE t (x)").connection.commit(),
         "not a RentSearch database"),
    ],
    ids=["garbage", "some-other-sqlite-file"],
)
def test_a_bad_file_is_refused_and_the_database_is_untouched(root: Path, make_file, message):
    live = config.paths().db
    seed(live, "keep-me")
    bad = root / "bad.db"
    make_file(bad)

    with pytest.raises(ValueError, match=message):
        import_db(bad)

    assert listing_ids(live) == ["keep-me"]
    assert not list(live.parent.glob("*.bak-*")), "no backup made: nothing was replaced"
    assert not list(live.parent.glob("*.importing"))


def test_import_refuses_while_the_worker_runs(root: Path):
    exported = root / "laptop.db"
    seed(exported, "new")
    live = config.paths().db
    seed(live, "keep-me")

    held = worker.acquire_lock()
    try:
        with pytest.raises(RuntimeError, match="worker is running"):
            import_db(exported)
    finally:
        worker.release_lock(held)

    assert listing_ids(live) == ["keep-me"]


def test_import_refuses_the_live_database_itself(root: Path):
    seed(config.paths().db, "a")
    with pytest.raises(ValueError, match="already the live database"):
        import_db(config.paths().db)


def test_import_of_a_missing_file(root: Path):
    with pytest.raises(FileNotFoundError):
        import_db(root / "nope.db")


# ---------- the CLI ----------


def test_cli_round_trip(root: Path, capsys):
    seed(config.paths().db, "a")
    out = root / "out.db"

    assert main(["export-db", "-o", str(out)]) == 0
    assert "exported 1 listing(s)" in capsys.readouterr().out

    assert main(["import-db", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "imported 1 listing(s)" in printed
    assert "previous database was kept" in printed


def test_cli_errors_are_one_line_not_a_traceback(root: Path, capsys):
    assert main(["export-db", "-o", str(root / "x.db")]) == 1
    assert main(["import-db", str(root / "missing.db")]) == 1
    assert "no database" in capsys.readouterr().err
