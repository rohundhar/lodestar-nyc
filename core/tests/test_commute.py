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


@respx.mock
async def test_no_transit_route_gives_none_and_an_error_never_a_walking_time():
    """# SPEC: the scan never falls back to walking."""
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json=no_route()))
    commute, error = await one_commute(
        sample_listing(), sample_destination(), next_weekday_departure()
    )
    assert commute.transit_min is None
    assert commute.walk_min is None
    assert error is not None
    assert "no transit route" in error.message
    assert error.retryable is False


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
