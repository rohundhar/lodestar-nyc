"""Health checks, as data.

The CLI formats these for a terminal and the `doctor` job writes them to its job log, so
both report exactly the same findings. Returning structured results rather than printing
is what makes that possible -- and what makes the Admin page's doctor button useful.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from . import config
from .models import to_nyc

log = logging.getLogger(__name__)

Level = Literal["ok", "warn", "fail", "skip"]

OPTIONAL_SECRETS = ("NYC_OPENDATA_APP_TOKEN", "ADMIN_PASSCODE")
SECRETS = (
    "GMAIL_ADDRESS",
    "GMAIL_APP_PASSWORD",
    "ANTHROPIC_API_KEY",
    "GOOGLE_MAPS_API_KEY",
    "ADMIN_PASSCODE",
    "NYC_OPENDATA_APP_TOKEN",
)


@dataclass
class Check:
    group: str
    name: str
    level: Level
    detail: str = ""

    @property
    def failed(self) -> bool:
        return self.level == "fail"


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if check.failed]

    @property
    def ok(self) -> bool:
        return not self.failures

    def add(self, group: str, name: str, level: Level, detail: str = "") -> None:
        self.checks.append(Check(group=group, name=name, level=level, detail=detail))


def _check_secrets(report: Report) -> None:
    secrets = config.load_secrets()
    for name in SECRETS:
        value = getattr(secrets, name.lower(), None)
        if value:
            report.add("secrets", name, "ok")
        elif name in OPTIONAL_SECRETS:
            report.add("secrets", name, "skip", "optional")
        else:
            report.add("secrets", name, "fail", "not set in .env")


def _check_database(report: Report) -> None:
    from .store import open_store

    paths = config.paths()
    try:
        with open_store() as store:
            run = store.latest_run()
            listings = len(store.all_listings())
        report.add(
            "database",
            str(paths.db),
            "ok",
            f"{listings} listing(s); last run: {run.run_id if run else 'none yet'}",
        )
    except Exception as exc:  # noqa: BLE001
        report.add("database", str(paths.db), "fail", str(exc))


def _check_static(report: Report) -> None:
    from .static_checks import validate_all

    static = config.paths().static
    for name, problems in validate_all().items():
        path = static / name
        if problems == ["missing"]:
            report.add("datasets", name, "warn", "not built yet (run its setup job)")
        elif problems:
            report.add("datasets", name, "fail", "; ".join(problems[:3]))
        else:
            built = to_nyc(datetime.fromtimestamp(path.stat().st_mtime))
            report.add(
                "datasets", name, "ok",
                f"{path.stat().st_size:,} bytes, built {built:%Y-%m-%d %H:%M}",
            )


def _check_imap(report: Report) -> None:
    """Actually log in. A wrong app password is the most common real failure."""
    from .ingest.gmail_imap import connect_gmail

    secrets = config.load_secrets()
    if not (secrets.gmail_address and secrets.gmail_app_password):
        report.add("gmail", "IMAP login", "skip", "credentials not set")
        return
    try:
        conn = connect_gmail()
    except Exception as exc:  # noqa: BLE001
        report.add(
            "gmail", "IMAP login", "fail",
            f"{exc} -- check GMAIL_APP_PASSWORD and that 2-Step Verification is on",
        )
        return
    try:
        label = config.load_config().alerts.label
        typ, _ = conn.select(f'"{label}"', readonly=True)
        report.add("gmail", "IMAP login", "ok", secrets.gmail_address)
        if typ == "OK":
            report.add("gmail", f"label {label!r}", "ok")
        else:
            report.add(
                "gmail", f"label {label!r}", "warn",
                "not found -- only the known sites' alerts will be picked up",
            )
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def _check_apis(report: Report) -> None:
    """One cheap call per key."""
    import asyncio

    secrets = config.load_secrets()

    if secrets.google_maps_api_key:
        from .geo.geocode import google_geocode

        try:
            found = asyncio.run(google_geocode("350 Fifth Ave, New York, NY"))
            report.add(
                "apis", "Google Geocoding", "ok" if found else "warn",
                "" if found else "the call worked but found nothing",
            )
        except Exception as exc:  # noqa: BLE001
            report.add("apis", "Google Geocoding", "fail", str(exc)[:200])

        from .tools.places import nearby

        try:
            asyncio.run(nearby(40.7484, -73.9857, ["supermarket"], 400))
            report.add("apis", "Google Places (New)", "ok")
        except Exception as exc:  # noqa: BLE001
            report.add(
                "apis", "Google Places (New)", "fail",
                f"{str(exc)[:160]} -- is 'Places API (New)' enabled?",
            )
    else:
        report.add("apis", "Google Maps", "skip", "GOOGLE_MAPS_API_KEY not set")

    if secrets.anthropic_api_key:
        try:
            asyncio.run(_ping_claude())
            report.add("apis", "Anthropic", "ok")
        except Exception as exc:  # noqa: BLE001
            report.add("apis", "Anthropic", "fail", str(exc)[:200])
    else:
        report.add("apis", "Anthropic", "skip", "ANTHROPIC_API_KEY not set")


async def _ping_claude() -> None:
    from pydantic import BaseModel

    from .llm import structured

    class Pong(BaseModel):
        pong: bool

    await structured(
        model=config.load_config().models.parser,
        system="Reply by setting pong to true.",
        user="ping",
        output=Pong,
        module="doctor",
        max_tokens=64,
    )


def run_checks(live: bool = True) -> Report:
    """Every health check. `live=False` skips the calls that need the network."""
    report = Report()
    _check_secrets(report)
    _check_database(report)
    _check_static(report)
    if live:
        _check_imap(report)
        _check_apis(report)
    else:
        report.add("gmail", "IMAP login", "skip", "offline")
        report.add("apis", "API keys", "skip", "offline")
    return report
