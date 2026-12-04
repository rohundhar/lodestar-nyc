"""The layer contract cannot silently fall behind the code.

`lint-imports` only checks the modules named in .importlinter. If someone adds a core
module and forgets to list it, the dashboard could import it and the contract would
still pass. This test closes that gap.
"""

from __future__ import annotations

import ast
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
    """Closes a hole in `lint-imports`.

    Streamlit pages are loose scripts, not modules of `rentsearch_dashboard`, so
    import-linter's graph does not reach them -- a page could import `rentsearch.store`
    and the contract would still pass. This walks every UI file's imports with `ast`.

    `dashboard/tests/` is excluded on purpose: a test may build a database to run the
    pages against, which is not something the pages themselves may do.
    """
    root = config.repo_root() / "dashboard"
    offenders: list[str] = []

    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if relative.parts[0] == "tests":
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            for module in _imported_core_modules(node):
                if module not in ALLOWED_CORE_IMPORTS:
                    offenders.append(f"{relative}: imports {module}")

    assert not offenders, (
        "the dashboard may import only rentsearch.api and rentsearch.api_models:\n  "
        + "\n  ".join(offenders)
    )


ALLOWED_CORE_IMPORTS = {"rentsearch.api", "rentsearch.api_models"}


def _imported_core_modules(node: ast.AST) -> list[str]:
    """Fully-qualified `rentsearch.*` modules a single import statement pulls in."""
    if isinstance(node, ast.Import):
        return [
            alias.name
            for alias in node.names
            if alias.name == "rentsearch" or alias.name.startswith("rentsearch.")
        ]
    if isinstance(node, ast.ImportFrom):
        source = node.module or ""
        if source == "rentsearch":
            # `from rentsearch import api` -- each name is its own module.
            return [f"rentsearch.{alias.name}" for alias in node.names]
        if source == "rentsearch" or source.startswith("rentsearch."):
            return [source]
    return []
