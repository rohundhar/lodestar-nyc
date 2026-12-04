"""Dashboard tests run against a seeded demo database and never touch the network.

This directory is deliberately NOT a package: `core/tests` already owns the importable
name `tests`, and two packages with one name collide during collection. So everything
shared lives in fixtures, which pytest discovers by path and injects without an import.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Tests may reach past the dashboard's own contract to build a database to run against;
# the pages under test may not, which is what the layer contract enforces.
from rentsearch import config
from rentsearch.demo import build

PROJECT = Path(__file__).resolve().parents[2]


def _workspace(root: Path, monkeypatch: pytest.MonkeyPatch, db_name: str) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text((PROJECT / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(root))
    monkeypatch.setenv("RENTSEARCH_DB", str(root / "data" / db_name))
    monkeypatch.delenv("ADMIN_PASSCODE", raising=False)
    config.paths.cache_clear()
    config.load_config.cache_clear()


@pytest.fixture
def demo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway workspace with demo.db seeded, and the API pointed at it."""
    root = tmp_path / "root"
    _workspace(root, monkeypatch, "demo.db")
    build(root / "data" / "demo.db")
    yield root
    config.paths.cache_clear()
    config.load_config.cache_clear()


@pytest.fixture
def empty_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace with a database but no listings, to exercise the empty states."""
    root = tmp_path / "empty"
    _workspace(root, monkeypatch, "rentsearch.db")
    yield root
    config.paths.cache_clear()
    config.load_config.cache_clear()


@pytest.fixture
def fresh_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace whose database file does not exist at all: a fresh clone."""
    root = tmp_path / "fresh"
    _workspace(root, monkeypatch, "nothing-here.db")
    yield root
    config.paths.cache_clear()
    config.load_config.cache_clear()
