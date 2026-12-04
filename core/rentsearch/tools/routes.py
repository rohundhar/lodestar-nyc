"""Google Routes API: walking times for nearby places, transit times for commutes.

Walking is used only for nearby places and stations. Commutes always use
travelMode: TRANSIT and never fall back to walking -- a 90-minute walk is not a
commute, and showing one as if it were would be worse than showing nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime

from pydantic import BaseModel

from ..config import load_secrets
from .http import HttpError, post_json

log = logging.getLogger(__name__)

MATRIX_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"

MATRIX_FIELDS = "originIndex,destinationIndex,duration,distanceMeters,condition"
# The field mask the spec specifies for transit routes.
ROUTE_FIELDS = (
    "routes.duration,"
    "routes.legs.steps.transitDetails,"
    "routes.legs.steps.travelMode,"
    "routes.legs.steps.staticDuration"
)

LatLng = tuple[float, float]


class TransitTrip(BaseModel):
    """One door-to-door transit trip."""

    transit_min: int
    walk_min: int | None = None
    transfers: int | None = None
    lines: list[str] = []


def _api_key() -> str:
    key = load_secrets().google_maps_api_key
    if not key:
        raise HttpError("GOOGLE_MAPS_API_KEY is not set", retryable=False)
    return key


def _headers(field_mask: str) -> dict[str, str]:
    return {
        "X-Goog-Api-Key": _api_key(),
        "X-Goog-FieldMask": field_mask,
        "Content-Type": "application/json",
    }


def _waypoint(point: LatLng) -> dict:
    return {"location": {"latLng": {"latitude": point[0], "longitude": point[1]}}}


def _seconds(value: str | int | float | None) -> int:
    """Durations arrive as "1680s"."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().rstrip("s")
    try:
        return int(float(text))
    except ValueError:
        return 0


def _minutes(seconds: int) -> int:
    """Round up: a 61-second walk is a 2-minute walk, not a 1-minute one."""
    return max(1, -(-seconds // 60)) if seconds else 0


async def walk_matrix(
    origin: LatLng, destinations: list[LatLng]
) -> list[tuple[int, int] | None]:
    """Walking (minutes, metres) from one origin to each destination, in order.

    None for a destination Google could not route to.
    """
    if not destinations:
        return []

    payload = await post_json(
        MATRIX_URL,
        json={
            "origins": [{"waypoint": _waypoint(origin)}],
            "destinations": [{"waypoint": _waypoint(d)} for d in destinations],
            "travelMode": "WALK",
            "units": "METRIC",
        },
        headers=_headers(MATRIX_FIELDS),
    )

    # computeRouteMatrix returns a flat array of elements, not necessarily in order.
    results: list[tuple[int, int] | None] = [None] * len(destinations)
    rows = payload if isinstance(payload, list) else payload.get("elements", [])
    for element in rows:
        index = element.get("destinationIndex")
        if index is None or not (0 <= index < len(destinations)):
            continue
        condition = element.get("condition", "ROUTE_EXISTS")
        if condition != "ROUTE_EXISTS":
            continue
        results[index] = (
            _minutes(_seconds(element.get("duration"))),
            int(element.get("distanceMeters") or 0),
        )
    return results


def parse_transit_route(payload: dict) -> TransitTrip | None:
    """Read minutes, walking, transfers and line names out of a computeRoutes reply."""
    routes = payload.get("routes") or []
    if not routes:
        return None
    route = routes[0]

    total_s = _seconds(route.get("duration"))
    walk_s = 0
    lines: list[str] = []

    for leg in route.get("legs") or []:
        for step in leg.get("steps") or []:
            mode = step.get("travelMode")
            if mode == "WALK":
                walk_s += _seconds(step.get("staticDuration"))
            elif mode == "TRANSIT":
                details = step.get("transitDetails") or {}
                line = (details.get("transitLine") or {})
                name = line.get("nameShort") or line.get("name")
                if name:
                    lines.append(str(name))

    if total_s <= 0:
        return None
    return TransitTrip(
        transit_min=_minutes(total_s),
        walk_min=_minutes(walk_s) if walk_s else 0,
        # Two train legs is one transfer.
        transfers=max(0, len(lines) - 1),
        lines=lines,
    )


async def transit_route(
    origin: LatLng, destination: LatLng, depart_at: datetime
) -> TransitTrip | None:
    """One door-to-door transit trip, or None when Google finds no transit route."""
    payload = await post_json(
        ROUTES_URL,
        json={
            "origin": {"location": _waypoint(origin)["location"]},
            "destination": {"location": _waypoint(destination)["location"]},
            "travelMode": "TRANSIT",
            "departureTime": depart_at.astimezone().isoformat(),
            "computeAlternativeRoutes": False,
        },
        headers=_headers(ROUTE_FIELDS),
    )
    return parse_transit_route(payload)
