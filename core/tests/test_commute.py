"""Transit commutes: parsed from real route shapes, cached, and never faked as walking."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
import respx

from rentsearch.models import NYC_TZ, now_nyc
from rentsearch.scans.commute import (
    backfill_commutes,
    commutes,
    next_weekday_departure,
    one_commute,
)
from rentsearch.store import Store
from rentsearch.tools import http
from rentsearch.tools.routes import ROUTES_URL
from tests.conftest import sample_destination, sample_listing


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)


def one_transfer_route() -> dict:
    """A recorded-shape response: walk, the 1 train, the M60-SBS bus, walk."""
    return {
        "routes": [
            {
                "duration": "1680s",
                "legs": [
                    {
                        "steps": [
                            {"travelMode": "WALK", "staticDuration": "300s"},
                            {
                                "travelMode": "TRANSIT",
                                "transitDetails": {"transitLine": {"nameShort": "1"}},
                            },
                            {
                                "travelMode": "TRANSIT",
                                "transitDetails": {"transitLine": {"nameShort": "M60-SBS"}},
                            },
                            {"travelMode": "WALK", "staticDuration": "240s"},
                        ]
                    }
                ],
            }
        ]
    }


def no_route() -> dict:
    return {"routes": []}


# ---------- departure time ----------


def test_departure_is_the_next_weekday_at_the_configured_time():
    # A Saturday afternoon -> the following Monday at 08:30.
    saturday = datetime(2026, 12, 5, 14, 0, tzinfo=NYC_TZ)
    departure = next_weekday_departure(after=saturday)
    assert departure.weekday() == 0
    assert (departure.hour, departure.minute) == (8, 30)
    assert departure.date() == datetime(2026, 12, 7).date()


def test_departure_is_always_in_the_future():
    """A cached commute must never show a departure that has already passed."""
    weekday_evening = datetime(2026, 12, 2, 20, 0, tzinfo=NYC_TZ)
    assert next_weekday_departure(after=weekday_evening) > weekday_evening


def test_a_weekday_morning_before_the_time_departs_today():
    early = datetime(2026, 12, 2, 6, 0, tzinfo=NYC_TZ)
    departure = next_weekday_departure(after=early)
    assert departure.date() == early.date()
    assert departure.hour == 8


def test_friday_evening_rolls_to_monday():
    friday = datetime(2026, 12, 4, 22, 0, tzinfo=NYC_TZ)
    assert next_weekday_departure(after=friday).weekday() == 0


# ---------- one commute ----------


@respx.mock
async def test_minutes_lines_and_transfers_are_parsed():
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json=one_transfer_route()))
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert error is None
    assert commute.transit_min == 28
    assert commute.walk_min == 9
    assert commute.transfers == 1
    assert commute.lines == ["1", "M60-SBS"]
    assert commute.destination_name == "Campus"


def drive_route_response(seconds: int = 2100, metres: int = 18500) -> dict:
    return {"routes": [{"duration": f"{seconds}s", "distanceMeters": metres}]}


@respx.mock
async def test_no_transit_route_falls_back_to_driving():
    """Real for parts of Staten Island and eastern Queens. Never a walking time."""
    respx.post(ROUTES_URL).mock(
        side_effect=[
            httpx.Response(200, json=no_route()),            # TRANSIT finds nothing
            httpx.Response(200, json=drive_route_response()),  # DRIVE does
        ]
    )
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert error is None
    assert commute.mode == "drive"
    assert commute.is_driving is True
    assert commute.transit_min == 35
    assert commute.distance_m == 18500
    assert commute.walk_min is None, "a drive has no in-trip walking"
    assert commute.lines == []


@respx.mock
async def test_the_fallback_asks_for_driving_not_walking():
    """# SPEC: walking is reserved for the nearby-place categories."""
    import json

    route = respx.post(ROUTES_URL).mock(
        side_effect=[
            httpx.Response(200, json=no_route()),
            httpx.Response(200, json=drive_route_response()),
        ]
    )
    await one_commute(sample_listing(), sample_destination(), next_weekday_departure())

    modes = [json.loads(call.request.content)["travelMode"] for call in route.calls]
    assert modes == ["TRANSIT", "DRIVE"]
    assert "WALK" not in modes, "a commute is never walked"


@respx.mock
async def test_a_transit_route_means_driving_is_never_asked_for():
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=one_transfer_route())
    )
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert error is None
    assert commute.mode == "transit"
    assert route.call_count == 1, "no point paying for a drive we will not show"


@respx.mock
async def test_neither_mode_routing_gives_none_and_an_error():
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json=no_route()))
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert commute.transit_min is None
    assert commute.walk_min is None, "never a walking time"
    assert error is not None
    assert "no transit or driving route" in error.message
    assert error.retryable is False


@respx.mock
async def test_a_driving_failure_after_no_transit_is_reported():
    # A 503 is retried three times by the HTTP policy, so supply three of them.
    respx.post(ROUTES_URL).mock(
        side_effect=[httpx.Response(200, json=no_route())] + [httpx.Response(503)] * 3
    )
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert commute.transit_min is None
    assert "driving failed" in error.message
    assert error.retryable is True


@respx.mock
async def test_a_routes_outage_is_retryable():
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(503))
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert commute.transit_min is None
    assert error.retryable is True
    assert error.part == "commute:1"


# ---------- several destinations, and caching ----------


@respx.mock
async def test_one_route_request_per_destination(store: Store):
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=one_transfer_route())
    )
    destinations = [
        store.save_destination(sample_destination(1, name="Campus")),
        store.save_destination(sample_destination(2, name="Office")),
    ]
    found, errors = await commutes(sample_listing(), destinations, store=store)

    assert errors == []
    assert [c.destination_name for c in found] == ["Campus", "Office"]
    assert route.call_count == 2


@respx.mock
async def test_results_come_back_in_the_destinations_own_order(store: Store):
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json=one_transfer_route()))
    destinations = [
        store.save_destination(sample_destination(2, name="Office")),
        store.save_destination(sample_destination(1, name="Campus")),
    ]
    found, _ = await commutes(sample_listing(), destinations, store=store)
    assert [c.destination_id for c in found] == [d.destination_id for d in destinations]


@respx.mock
async def test_a_cached_commute_costs_no_request(store: Store):
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=one_transfer_route())
    )
    destination = store.save_destination(sample_destination())
    listing = sample_listing()

    await commutes(listing, [destination], store=store)
    await commutes(listing, [destination], store=store)
    assert route.call_count == 1


@respx.mock
async def test_editing_a_destination_invalidates_its_cache(store: Store):
    """# SPEC: "when a destination is added or edited, the next run fills in its commutes"."""
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=one_transfer_route())
    )
    destination = store.save_destination(sample_destination())
    listing = sample_listing()
    await commutes(listing, [destination], store=store)

    edited = store.save_destination(
        destination.model_copy(
            update={"address": "500 W 120th St", "lat": 40.81, "updated_at": now_nyc()}
        )
    )
    await commutes(listing, [edited], store=store)
    assert route.call_count == 2


@respx.mock
async def test_bypassing_the_cache_re_routes(store: Store):
    """What the rescan job needs."""
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=one_transfer_route())
    )
    destination = store.save_destination(sample_destination())
    listing = sample_listing()
    await commutes(listing, [destination], store=store)
    await commutes(listing, [destination], store=store, bypass_cache=True)
    assert route.call_count == 2


@respx.mock
async def test_a_failed_commute_is_not_cached(store: Store):
    """Otherwise a transient outage hides the commute for 90 days."""
    route = respx.post(ROUTES_URL).mock(return_value=httpx.Response(503))
    destination = store.save_destination(sample_destination())
    listing = sample_listing()

    await commutes(listing, [destination], store=store)
    assert store.get_commute(listing.building_key, destination) is None
    await commutes(listing, [destination], store=store)
    assert route.call_count == 6, "3 attempts per call, twice"


async def test_no_destinations_means_no_work():
    assert await commutes(sample_listing(), []) == ([], [])


# ---------- backfill ----------


@respx.mock
async def test_backfill_fills_a_new_destination_for_existing_listings(store: Store):
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json=one_transfer_route()))
    listing = sample_listing()
    store.save_listing(listing)
    destination = store.save_destination(sample_destination())

    missing = store.listings_missing_commutes([destination])
    assert [l.listing_id for l in missing] == [listing.listing_id]

    filled = await backfill_commutes(missing, [destination], store)
    assert filled[listing.listing_id][0].transit_min == 28
    assert store.listings_missing_commutes([destination]) == []


# ---------- the rule itself ----------


def test_walking_is_only_ever_requested_for_nearby_places():
    """The project's rule, enforced rather than just documented.

    WALK belongs to the categories a renter walks to -- groceries, delis, the subway.
    A saved destination is a commute: transit, or driving, never walking. This asserts
    the only WALK request in the codebase lives in walk_matrix.
    """
    import ast
    from pathlib import Path

    from rentsearch import config

    walking_sites: list[str] = []
    for path in sorted((config.repo_root() / "core" / "rentsearch").rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            # A dict literal with "travelMode": "WALK" is a routing request.
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(key, ast.Constant) and key.value == "travelMode"
                    and isinstance(value, ast.Constant) and value.value == "WALK"
                ):
                    walking_sites.append(
                        f"{path.relative_to(config.repo_root())}:{node.lineno}"
                    )

    assert len(walking_sites) == 1, (
        "walking should be requested in exactly one place (routes.walk_matrix); found: "
        f"{walking_sites}"
    )
    assert "tools/routes.py" in walking_sites[0]


def test_the_commute_scan_never_imports_the_walking_matrix():
    import ast
    from pathlib import Path

    from rentsearch import config

    source = (config.repo_root() / "core" / "rentsearch" / "scans" / "commute.py").read_text()
    tree = ast.parse(source)
    names = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert "walk_matrix" not in names
    assert "walk_matrix" not in source
