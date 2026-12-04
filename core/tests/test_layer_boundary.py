"""The layer contract cannot silently fall behind the code.

`lint-imports` only checks the modules named in .importlinter. If someone adds a core
module and forgets to list it, the dashboard could import it and the contract would
still pass. This test closes that gap.
"""

from __future__ import annotations

import configparser

import pytest

from rentsearch import config

CONTRACT = "importlinter:contract:dashboard-only-through-api"
# The two modules that *are* the contract, so they are deliberately not forbidden.
ALLOWED = {"api", "api_models"}


@pytest.fixture
def forbidden() -> set[str]:
    parser = configparser.ConfigParser()
    parser.read(config.repo_root() / ".importlinter")
    raw = parser[CONTRACT]["forbidden_modules"]
    return {line.strip() for line in raw.strip().splitlines() if line.strip()}


def _core_modules() -> set[str]:
    """Top-level modules and subpackages of `rentsearch`."""
    root = config.repo_root() / "core" / "rentsearch"
    names = set()
    for path in root.iterdir():
        if path.name.startswith(("_", ".")):
            continue
        if path.is_dir() and (path / "__init__.py").exists():
            names.add(path.name)
        elif path.suffix == ".py":
            names.add(path.stem)
    return names


def test_every_core_module_is_either_forbidden_or_the_contract(forbidden: set[str]):
    listed = {name.removeprefix("rentsearch.") for name in forbidden}
    unlisted = _core_modules() - listed - ALLOWED
    assert not unlisted, (
        "new core module(s) not covered by .importlinter: "
        f"{sorted(unlisted)} — add them to forbidden_modules in the "
        f"'{CONTRACT}' contract so the dashboard cannot import them"
    )


def test_contract_names_only_modules_that_exist(forbidden: set[str]):
    """A stale name makes lint-imports fail outright; catch it here with a clearer message."""
    listed = {name.removeprefix("rentsearch.") for name in forbidden}
    missing = listed - _core_modules()
    assert not missing, f"removed core module(s) still listed in .importlinter: {sorted(missing)}"


def test_the_dashboard_imports_nothing_from_core_outside_the_contract():
    """Phase 1: the UI is a skeleton. Pages arrive in phase 9 and may use only the API."""
    root = config.repo_root() / "dashboard"
    offenders = []
    for path in root.rglob("*.py"):
        for line in path.read_text().splitlines():
            if "import" in line and "rentsearch" in line:
                if "rentsearch.api" not in line and "rentsearch_dashboard" not in line:
                    offenders.append(f"{path.relative_to(root)}: {line.strip()}")
    assert not offenders, offenders
