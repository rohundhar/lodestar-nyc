"""The building scan: flood zones, rent stabilization and housing-code violations.

All three lookups run concurrently and none of them can fail the scan. Whatever
succeeded is returned, and each failure becomes a ScanError the dashboard can show.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from pathlib import Path

from ..config import load_config
from ..models import (
    BuildingScan,
    Listing,
    RentStabResult,
    ScanError,
    ViolationsResult,
    Violation,
    now_nyc,
)
from ..tools import flood, hpd, rent_stab
from ..tools.http import HttpError

log = logging.getLogger(__name__)

MAX_ITEMS = 200


def _flood_part(listing: Listing, static_dir: Path | None):
    try:
        return flood.lookup(listing.location.lat, listing.location.lng, static_dir=static_dir)
    except Exception as exc:  # noqa: BLE001 - a scan never raises
        return None, [ScanError(part="flood", message=str(exc), retryable=False)]


def _rent_stab_part(listing: Listing, static_dir: Path | None):
    try:
        result = rent_stab.lookup(
            listing.location.bbl,
            listing.location.formatted_address,
            static_dir=static_dir,
        )
        return result, []
    except FileNotFoundError:
        return None, [
            ScanError(
                part="rent_stab",
                message=f"{rent_stab.RENT_STABILIZED_CSV} is missing; run setup_rent_stab",
                retryable=False,
            )
        ]
    except Exception as exc:  # noqa: BLE001
        return None, [ScanError(part="rent_stab", message=str(exc), retryable=False)]


async def _violations_part(listing: Listing):
    window_years = load_config().scan.violations_window_years
    since = date.today() - timedelta(days=365 * window_years)
    try:
        items = await hpd.violations(listing.location.bbl or "", since)
    except HttpError as exc:
        return None, [ScanError(part="hpd", message=str(exc), retryable=exc.retryable)]
    except Exception as exc:  # noqa: BLE001
        return None, [ScanError(part="hpd", message=str(exc), retryable=False)]

    return _summarize_violations(items, listing.details.unit, window_years), []


def _summarize_violations(
    items: list[Violation], unit: str | None, window_years: int
) -> ViolationsResult:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.hazard_class] = counts.get(item.hazard_class, 0) + 1
    return ViolationsResult(
        window_years=window_years,
        open_count=sum(1 for item in items if item.is_open),
        counts_by_class=counts,
        in_listing_unit=hpd.in_unit(items, unit),
        items=items[:MAX_ITEMS],
    )


async def building_scan(listing: Listing, static_dir: Path | None = None) -> BuildingScan:
    """Scan one building. Never raises; partial results carry their errors."""
    loop = asyncio.get_running_loop()

    # flood and rent_stab are CPU/disk bound, so they go to threads rather than
    # blocking the event loop while HPD is in flight.
    flood_task = loop.run_in_executor(None, _flood_part, listing, static_dir)
    rent_stab_task = loop.run_in_executor(None, _rent_stab_part, listing, static_dir)
    violations_task = asyncio.ensure_future(_violations_part(listing))

    (flood_result, flood_errors), (stab_result, stab_errors), (violations_result, hpd_errors) = (
        await asyncio.gather(flood_task, rent_stab_task, violations_task)
    )

    errors = [*flood_errors, *stab_errors, *hpd_errors]
    if errors:
        log.info(
            "building scan for %s finished with %d error(s): %s",
            listing.building_key,
            len(errors),
            ", ".join(e.part for e in errors),
        )

    return BuildingScan(
        building_key=listing.building_key,
        scanned_at=now_nyc(),
        flood=flood_result,
        rent_stab=stab_result,
        violations=violations_result,
        errors=errors,
    )


def is_cacheable(scan: BuildingScan) -> bool:
    """A transient failure must not be cached for the full 30-day TTL.

    # SPEC: the spec caches every scan for 30 days unconditionally, so one HPD 503 would
    # leave a building with no violation data for a month.
    """
    return not any(error.retryable for error in scan.errors)
