"""Health checks, as structured data that both the CLI and the job report."""

from __future__ import annotations

from pathlib import Path

import pytest

from rentsearch import config
from rentsearch.cli import main
from rentsearch.doctor import Report, run_checks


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


def test_offline_checks_never_touch_the_network(root: Path):
    report = run_checks(live=False)
    skipped = [c.name for c in report.checks if c.level == "skip"]
    assert "IMAP login" in skipped
    assert "API keys" in skipped


def test_a_missing_dataset_is_a_warning_not_a_failure(root: Path):
    """They are not built until phase 2, which must not make `doctor` fail."""
    report = run_checks(live=False)
    datasets = [c for c in report.checks if c.group == "datasets"]
    assert len(datasets) == 6
    assert all(c.level == "warn" for c in datasets)
    assert report.ok, "missing datasets alone must not fail the health check"


def test_a_missing_required_secret_is_a_failure(root: Path, monkeypatch):
    monkeypatch.setattr(
        "rentsearch.doctor.config.load_secrets", lambda: config.Secrets()
    )
    report = run_checks(live=False)
    failed = {c.name for c in report.failures}
    assert "GMAIL_ADDRESS" in failed
    assert "ANTHROPIC_API_KEY" in failed
    assert "ADMIN_PASSCODE" not in failed, "optional"
    assert "NYC_OPENDATA_APP_TOKEN" not in failed, "optional"


def test_a_corrupt_dataset_is_a_failure(root: Path):
    (root / "data" / "static" / "subway_stations.csv").write_text("wrong,columns\n1,2\n")
    report = run_checks(live=False)
    bad = next(c for c in report.checks if c.name == "subway_stations.csv")
    assert bad.level == "fail"
    assert "missing column" in bad.detail
    assert not report.ok


def test_the_database_is_reported(root: Path):
    report = run_checks(live=False)
    database = next(c for c in report.checks if c.group == "database")
    assert database.level == "ok"
    assert "0 listing(s)" in database.detail


def test_the_report_groups_its_checks(root: Path):
    groups = [c.group for c in run_checks(live=False).checks]
    assert groups == sorted(groups, key=groups.index), "grouped, not interleaved"
    assert set(groups) == {"secrets", "database", "datasets", "gmail", "apis"}


def test_the_cli_prints_every_check_and_exits_zero(root: Path, capsys):
    assert main(["doctor", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "secrets" in out and "datasets" in out
    assert "all checks passed" in out


def test_the_cli_exits_nonzero_on_a_real_problem(root: Path, capsys):
    (root / "data" / "static" / "westegg_rents.csv").write_text("nope\n")
    assert main(["doctor", "--offline"]) == 1
    assert "problem(s)" in capsys.readouterr().out


def test_an_empty_report_is_ok():
    assert Report().ok is True
