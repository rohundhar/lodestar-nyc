"""Put a freshly built dataset into data/static/, safely.

Technical Spec: "Every setup job writes to a temporary file, validates it, then swaps it
in and keeps the previous file as a backup (admin.keep_static_backups)."

That order matters. A builder that wrote straight to the live path would, on a bad
download, replace working data with rubbish — and the tools hot-reload on mtime, so the
rubbish would be picked up immediately. Here nothing touches the live file until the new
one has passed its contract.
"""

from __future__ import annotations

import csv
import io
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..config import load_config, paths
from ..models import now_nyc
from ..static_checks import validate_path

log = logging.getLogger(__name__)


class InstallResult(BaseModel):
    name: str
    rows: int
    path: str
    backup_path: str | None = None
    replaced: bool = True


class ContractFailed(RuntimeError):
    """The built file did not pass its contract, so the live file was left alone."""

    def __init__(self, name: str, problems: list[str]):
        self.name = name
        self.problems = problems
        super().__init__(
            f"{name} failed its contract and was NOT installed: " + "; ".join(problems[:5])
        )


def to_csv(headers: list[str], rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue()


def install(name: str, content: str, static_dir: Path | None = None) -> InstallResult:
    """Validate `content` as `name`, then swap it in. Raises ContractFailed if it is bad."""
    directory = static_dir or paths().static
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name

    # 1. Write beside the target, never over it.
    staging = directory / f".{name}.incoming"
    staging.write_text(content)

    # 2. Check the new file against its contract before it can be seen.
    try:
        problems = validate_path(name, staging)
    except Exception as exc:  # noqa: BLE001 - a broken check must not install anything
        staging.unlink(missing_ok=True)
        raise ContractFailed(name, [f"the contract check itself failed: {exc}"]) from exc
    if problems:
        staging.unlink(missing_ok=True)
        raise ContractFailed(name, problems)

    # 3. Keep the file it replaces.
    backup_path: str | None = None
    if target.exists():
        stamp = now_nyc().strftime("%Y%m%d-%H%M%S")
        backup = directory / f"{name}.bak-{stamp}"
        backup.write_bytes(target.read_bytes())
        backup_path = str(backup)

    # 4. Swap. os.replace is atomic, so a reader never sees a half-written file.
    staging.replace(target)
    prune_backups(name, directory)

    rows = max(0, content.count("\n") - 1) if name.endswith(".csv") else 0
    log.info("installed %s (%d rows)", name, rows)
    return InstallResult(
        name=name, rows=rows, path=str(target), backup_path=backup_path, replaced=True
    )


def prune_backups(name: str, static_dir: Path | None = None) -> int:
    """Keep the newest admin.keep_static_backups backups of `name`; delete the rest."""
    directory = static_dir or paths().static
    keep = load_config().admin.keep_static_backups
    backups = sorted(directory.glob(f"{name}.bak-*"), reverse=True)
    removed = 0
    for stale in backups[keep:]:
        stale.unlink(missing_ok=True)
        removed += 1
    return removed
