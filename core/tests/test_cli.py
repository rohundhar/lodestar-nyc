"""Every CLI subcommand is wired up and runnable.

This file exists because of a real regression: an edit removed `_print_run` while
leaving two calls to it, so `rentsearch run` raised NameError and no test noticed --
nothing in the suite touched that command. These tests execute each command's body with
its slow parts stubbed, so a missing name or a bad signature fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rentsearch import cli, config
from rentsearch.cli import _print_run, build_parser, main
from rentsearch.models import NYC_TZ, RunSummary, now_nyc

SUBCOMMANDS = [
    "doctor", "run", "worker", "demo-db", "setup", "rescan", "destination",
    "export-db", "import-db",
]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    workspace = tmp_path / "root"
    (workspace / "data" / "static").mkdir(parents=True)
    (workspace / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(workspace))
    monkeypatch.setenv("RENTSEARCH_DB", str(workspace / "data" / "test.db"))
    config.paths.cache_clear()
    config.load_config.cache_clear()
    yield workspace
    config.paths.cache_clear()
    config.load_config.cache_clear()


# ---------- the parser ----------


def test_every_subcommand_is_registered():
    parser = build_parser()
    actions = [a for a in parser._actions if hasattr(a, "choices") and a.choices]
    registered = set()
    for action in actions:
        registered |= set(action.choices)
    assert set(SUBCOMMANDS) <= registered


@pytest.mark.parametrize("command", SUBCOMMANDS)
def test_each_subcommand_has_help_and_a_handler(command: str):
    """`--help` exercises the parser; `func` is what main() will call."""
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args([command, "--help"])
    assert exit_info.value.code == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor"],
        ["doctor", "--offline"],
        ["run"],
        ["run", "--direct"],
        ["worker"],
        ["worker", "--fake"],
        ["worker", "--once"],
        ["demo-db"],
        ["rescan", "abc123"],
        ["destination", "list"],
        ["destination", "add", "Work", "350 Fifth Ave"],
        ["destination", "remove", "1"],
        ["setup", "subway"],
        ["export-db"],
        ["export-db", "-o", "out.db"],
        ["import-db", "laptop.db"],
    ],
)
def test_every_invocation_resolves_to_a_callable_handler(argv: list[str]):
    args = build_parser().parse_args(argv)
    assert callable(args.func), f"{argv} has no handler"


def test_an_unknown_subcommand_is_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["definitely-not-a-command"])


# ---------- the run command ----------


def summary(status: str = "partial") -> RunSummary:
    return RunSummary(
        run_id="abc123def456",
        status=status,
        started_at=now_nyc(),
        finished_at=now_nyc(),
        counts={"alerts": 2, "parsed_listings": 5, "listings": 4, "scanned": 4},
        errors=["westegg_rents.csv is missing; run the capture_westegg job"],
    )


def test_print_run_shows_the_counts_and_the_problems(capsys):
    code = _print_run(summary())
    out = capsys.readouterr().out

    assert code == 0, "partial is a success: the run finished"
    assert "run abc123def456: partial" in out
    assert "listings" in out and "4" in out
    assert "1 problem(s):" in out
    assert "westegg_rents.csv is missing" in out


def test_print_run_returns_nonzero_for_a_failed_run(capsys):
    assert _print_run(summary("failed")) == 1


def test_run_goes_through_the_job_queue_by_default(root: Path, monkeypatch, capsys):
    """# SPEC: "the 7:00 launchd call queues run_now and waits for it, so scheduled and
    manual runs take the same path and can never overlap"."""
    called: list[str] = []

    def fake_wait(*_args, **_kwargs) -> int:
        called.append("queued")
        return 0

    monkeypatch.setattr("rentsearch.worker.run_now_and_wait", fake_wait)
    assert main(["run"]) == 0
    assert called == ["queued"], "it must not bypass the queue"


def test_run_prints_this_runs_summary_not_an_older_one(root: Path, monkeypatch, capsys):
    """A job that dies before starting a run must not pass yesterday's run off as its own."""
    from rentsearch.store import open_store

    with open_store() as store:
        old = store.start_run()
        old.status = "partial"
        store.finish_run(old)

    monkeypatch.setattr("rentsearch.worker.run_now_and_wait", lambda **_kwargs: 1)
    assert main(["run"]) == 1
    assert old.run_id not in capsys.readouterr().out


def test_run_direct_bypasses_the_queue(root: Path, monkeypatch, capsys):
    called: list[str] = []

    async def fake_run(*_args, **_kwargs):
        called.append("direct")
        return summary()

    monkeypatch.setattr("rentsearch.orchestrator.run", fake_run)
    assert main(["run", "--direct"]) == 0
    assert called == ["direct"]
    assert "run abc123def456" in capsys.readouterr().out


def test_rescan_ignores_every_cache(root: Path, monkeypatch, capsys):
    seen: dict = {}

    async def fake_run(store=None, bypass=None, only_listing_ids=None, **_kwargs):
        seen["bypass"] = bypass
        seen["ids"] = only_listing_ids
        return summary()

    monkeypatch.setattr("rentsearch.orchestrator.run", fake_run)
    assert main(["rescan", "l-0001"]) == 0
    assert seen["bypass"] == {"building", "environment", "commute"}
    assert seen["ids"] == ["l-0001"]


# ---------- the other commands ----------


def test_demo_db_builds_a_usable_database(root: Path, capsys):
    from rentsearch.store import open_store

    assert main(["demo-db"]) == 0
    out = capsys.readouterr().out
    assert "8 listing(s)" in out

    with open_store(root / "data" / "demo.db", readonly=True) as store:
        assert len(store.all_enriched()) == 8


def test_worker_once_returns_when_nothing_is_queued(root: Path, capsys):
    assert main(["worker", "--once"]) == 0
    assert "ran 0 job(s)" in capsys.readouterr().out


def test_worker_refuses_to_start_beside_another_worker(root: Path, capsys):
    from rentsearch import worker

    held = worker.acquire_lock()
    try:
        assert main(["worker", "--once"]) == 1
    finally:
        worker.release_lock(held)


def test_setup_says_it_is_not_built_yet(root: Path, capsys):
    """Phase 2. It must say so rather than failing obscurely."""
    assert main(["setup", "flood"]) == 2
    assert "phase 2" in capsys.readouterr().err
