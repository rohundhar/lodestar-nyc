"""Door-to-door time from a listing to each saved destination.

Transit first. If Google finds no transit route at all -- which really happens in parts
of Staten Island and eastern Queens -- fall back to driving and say so. Never walking:
a two-hour walk shown where a commute belongs would be worse than an honest blank, and
walking is reserved for the nearby-place categories a renter actually walks to.

Results are cached per (building_key, destination_id), and editing a destination's
address invalidates its rows via the destination's updated_at.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import load_config
from ..models import NYC_TZ, CommuteTime, Destination, Listing, ScanError, now_nyc
from ..tools import routes
from ..tools.http import HttpError

log = logging.getLogger(__name__)

FRIDAY = 4


def next_weekday_departure(
    after: datetime | None = None, tz: ZoneInfo = NYC_TZ
) -> datetime:
    """The next weekday at commute.depart_local_time, in New York time.

    Always strictly in the future, so a cached commute's departure never reads as a time
    that has already passed.
    """
    hour, minute = load_config().commute.depart_hour_minute
    now = (after or now_nyc()).astimezone(tz)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    while candidate.weekday() > FRIDAY:
        candidate += timedelta(days=1)
    return candidate


async def one_commute(
    listing: Listing, destination: Destination, depart_at: datetime
) -> tuple[CommuteTime, ScanError | None]:
    """One listing-to-destination transit trip."""
    origin = (listing.location.lat, listing.location.lng)
    target = (destination.lat, destination.lng)
    base = {
        "destination_id": destination.destination_id,
        "destination_name": destination.name,
        "depart_at": depart_at,
        "computed_at": now_nyc(),
    }

    def failed(message: str, retryable: bool) -> tuple[CommuteTime, ScanError]:
        return (
            CommuteTime(**base),
            ScanError(
                part=f"commute:{destination.destination_id}",
                message=message,
                retryable=retryable,
            ),
        )

    # 1. Transit, which is what almost every NYC commute actually is.
    try:
        trip = await routes.transit_route(origin, target, depart_at)
    except HttpError as exc:
        return failed(str(exc), exc.retryable)
    except Exception as exc:  # noqa: BLE001 - a scan never raises
        return failed(str(exc), False)

    # 2. Driving, only when there is no transit route at all. Never walking.
    if trip is None:
        log.info(
            "no transit route to %s; trying driving", destination.name
        )
        try:
            trip = await routes.drive_route(origin, target, depart_at)
        except HttpError as exc:
            return failed(f"no transit route, and driving failed: {exc}", exc.retryable)
        except Exception as exc:  # noqa: BLE001
            return failed(f"no transit route, and driving failed: {exc}", False)

    if trip is None:
        return failed(f"no transit or driving route to {destination.name}", False)

    return (
        CommuteTime(
            **base,
            mode=trip.mode,
            transit_min=trip.transit_min,
            walk_min=trip.walk_min,
            transfers=trip.transfers,
            lines=trip.lines,
            distance_m=trip.distance_m,
        ),
        None,
    )


async def commutes(
    listing: Listing,
    destinations: list[Destination],
    store=None,
    bypass_cache: bool = False,
) -> tuple[list[CommuteTime], list[ScanError]]:
    """Transit times to every saved destination, from cache where it is still fresh."""
    if not destinations:
        return [], []

    depart_at = next_weekday_departure()
    cached: dict[int, CommuteTime] = {}
    todo: list[Destination] = []

    for destination in destinations:
        hit = (
            None
            if store is None or bypass_cache
            else store.get_commute(listing.building_key, destination)
        )
        if hit is not None:
            cached[destination.destination_id] = hit
        else:
            todo.append(destination)

    computed = await asyncio.gather(
        *(one_commute(listing, d, depart_at) for d in todo)
    )

    errors: list[ScanError] = []
    for commute, error in computed:
        cached[commute.destination_id] = commute
        if error is not None:
            errors.append(error)
        elif store is not None:
            # Only a real route is worth caching for 90 days.
            store.save_commute(listing.building_key, commute)

    ordered = [cached[d.destination_id] for d in destinations if d.destination_id in cached]
    return ordered, errors


async def backfill_commutes(
    listings: list[Listing], destinations: list[Destination], store
) -> dict[str, list[CommuteTime]]:
    """Fill in commutes for listings already on the dashboard.

    Runs after a destination is added or edited. Returns the new commutes per listing_id
    so the caller can refresh those listings' flags and summaries -- the commutes table
    is authoritative, and a frozen EnrichedListing would otherwise keep showing the old
    figures.
    """
    filled: dict[str, list[CommuteTime]] = {}
    for listing in listings:
        found, errors = await commutes(listing, destinations, store=store)
        if errors:
            log.info(
                "backfill for %s had %d error(s)", listing.listing_id, len(errors)
            )
        filled[listing.listing_id] = found
    return filled
