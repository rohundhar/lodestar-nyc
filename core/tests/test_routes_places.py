"""Routes and Places clients: field masks, duration parsing, walking times."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
import respx

from rentsearch.models import NYC_TZ
from rentsearch.tools import http
from rentsearch.tools.places import NEARBY_URL, TEXT_URL, nearby, text_search
from rentsearch.tools.routes import (
    MATRIX_URL,
    ROUTES_URL,
    parse_transit_route,
    transit_route,
    walk_matrix,
)

ORIGIN = (40.7963, -73.9714)
DEPART = datetime(2026, 12, 7, 8, 30, tzinfo=NYC_TZ)


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)


def matrix(*elements: dict) -> list[dict]:
    return list(elements)


def element(index: int, seconds: int, metres: int, condition: str = "ROUTE_EXISTS") -> dict:
    return {
        "originIndex": 0,
        "destinationIndex": index,
        "duration": f"{seconds}s",
        "distanceMeters": metres,
        "condition": condition,
    }


# ---------- the walking matrix ----------


@respx.mock
async def test_walking_times_come_back_in_destination_order():
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(
            200, json=matrix(element(1, 300, 400), element(0, 120, 160))
        )
    )
    got = await walk_matrix(ORIGIN, [(40.1, -73.1), (40.2, -73.2)])
    assert got == [(2, 160), (5, 400)], "results must be re-ordered by destinationIndex"


@respx.mock
async def test_a_destination_with_no_route_is_none():
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(
            200,
            json=matrix(element(0, 120, 160), element(1, 0, 0, condition="ROUTE_NOT_FOUND")),
        )
    )
    assert await walk_matrix(ORIGIN, [(40.1, -73.1), (40.2, -73.2)]) == [(2, 160), None]


@respx.mock
async def test_durations_round_up_to_whole_minutes():
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(200, json=matrix(element(0, 61, 80)))
    )
    assert await walk_matrix(ORIGIN, [(40.1, -73.1)]) == [(2, 80)]


@respx.mock
async def test_the_matrix_request_uses_walking_and_the_right_field_mask():
    route = respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(200, json=matrix(element(0, 120, 160)))
    )
    await walk_matrix(ORIGIN, [(40.1, -73.1)])
    request = route.calls[0].request
    body = json.loads(request.content)
    assert body["travelMode"] == "WALK"
    assert request.headers["X-Goog-Api-Key"] == "test-key"
    assert "duration" in request.headers["X-Goog-FieldMask"]
    assert "destinationIndex" in request.headers["X-Goog-FieldMask"]


async def test_no_destinations_means_no_request():
    assert await walk_matrix(ORIGIN, []) == []


# ---------- transit routes ----------


def transit_payload(
    total_s: int = 1680, steps: list[dict] | None = None
) -> dict:
    if steps is None:
        steps = [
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
    return {"routes": [{"duration": f"{total_s}s", "legs": [{"steps": steps}]}]}


def test_a_trip_with_one_transfer_is_parsed():
    trip = parse_transit_route(transit_payload())
    assert trip.transit_min == 28
    assert trip.walk_min == 9          # 300s + 240s = 540s -> 9 min
    assert trip.transfers == 1         # two transit legs
    assert trip.lines == ["1", "M60-SBS"]


def test_a_single_seat_ride_has_no_transfers():
    trip = parse_transit_route(
        transit_payload(
            steps=[
                {"travelMode": "WALK", "staticDuration": "180s"},
                {"travelMode": "TRANSIT",
                 "transitDetails": {"transitLine": {"nameShort": "A"}}},
            ]
        )
    )
    assert trip.transfers == 0
    assert trip.lines == ["A"]


def test_a_line_without_a_short_name_falls_back_to_its_full_name():
    trip = parse_transit_route(
        transit_payload(
            steps=[{"travelMode": "TRANSIT",
                    "transitDetails": {"transitLine": {"name": "Metro-North Hudson"}}}]
        )
    )
    assert trip.lines == ["Metro-North Hudson"]


def test_no_routes_means_no_trip():
    assert parse_transit_route({"routes": []}) is None
    assert parse_transit_route({}) is None


def test_a_zero_duration_route_is_not_a_trip():
    assert parse_transit_route({"routes": [{"duration": "0s", "legs": []}]}) is None


@respx.mock
async def test_the_transit_request_uses_the_specified_field_mask():
    route = respx.post(ROUTES_URL).mock(
        return_value=httpx.Response(200, json=transit_payload())
    )
    await transit_route(ORIGIN, (40.8075, -73.9626), DEPART)

    request = route.calls[0].request
    body = json.loads(request.content)
    mask = request.headers["X-Goog-FieldMask"]
    assert body["travelMode"] == "TRANSIT"
    assert body["computeAlternativeRoutes"] is False
    assert "departureTime" in body
    assert "routes.legs.steps.transitDetails" in mask
    assert "routes.legs.steps.staticDuration" in mask


@respx.mock
async def test_google_finding_no_transit_route_returns_none():
    respx.post(ROUTES_URL).mock(return_value=httpx.Response(200, json={"routes": []}))
    assert await transit_route(ORIGIN, (40.8, -73.9), DEPART) is None


# ---------- places ----------


def place(
    place_id: str = "p-1",
    name: str = "Westside Market",
    primary: str = "grocery_store",
    types: list[str] | None = None,
    lat: float = 40.7955,
    lng: float = -73.9725,
) -> dict:
    return {
        "id": place_id,
        "displayName": {"text": name},
        "primaryType": primary,
        "types": types or [primary, "food", "store"],
        "location": {"latitude": lat, "longitude": lng},
    }


@respx.mock
async def test_nearby_returns_candidates_with_walking_times():
    respx.post(NEARBY_URL).mock(
        return_value=httpx.Response(200, json={"places": [place(), place("p-2", "C-Town")]})
    )
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(
            200, json=matrix(element(0, 540, 700), element(1, 180, 240))
        )
    )
    found = await nearby(*ORIGIN, ["supermarket"], 800)

    assert [c.place_id for c in found] == ["p-2", "p-1"], "nearest walk first"
    assert found[0].walk_min == 3 and found[0].walk_m == 240


@respx.mock
async def test_the_nearby_request_restricts_by_radius_and_ranks_by_distance():
    route = respx.post(NEARBY_URL).mock(
        return_value=httpx.Response(200, json={"places": []})
    )
    await nearby(*ORIGIN, ["supermarket", "grocery_store"], 1600)
    body = json.loads(route.calls[0].request.content)
    assert body["includedTypes"] == ["supermarket", "grocery_store"]
    assert body["rankPreference"] == "DISTANCE"
    assert body["locationRestriction"]["circle"]["radius"] == 1600.0
    assert body["maxResultCount"] == 20


@respx.mock
async def test_text_search_biases_to_the_building():
    route = respx.post(TEXT_URL).mock(
        return_value=httpx.Response(200, json={"places": [place("p-9", "Tony's Bodega")]})
    )
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(200, json=matrix(element(0, 120, 150)))
    )
    found = await text_search("bodega", *ORIGIN, 800)

    body = json.loads(route.calls[0].request.content)
    assert body["textQuery"] == "bodega"
    assert "locationBias" in body
    assert found[0].name == "Tony's Bodega"


@respx.mock
async def test_a_place_without_an_id_or_location_is_skipped():
    respx.post(NEARBY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "places": [
                    {"displayName": {"text": "No id"}, "location": {"latitude": 1, "longitude": 2}},
                    {"id": "p-x", "displayName": {"text": "No location"}},
                    place("p-ok"),
                ]
            },
        )
    )
    respx.post(MATRIX_URL).mock(
        return_value=httpx.Response(200, json=matrix(element(0, 120, 150)))
    )
    found = await nearby(*ORIGIN, ["supermarket"], 800)
    assert [c.place_id for c in found] == ["p-ok"]


@respx.mock
async def test_candidates_survive_a_walking_matrix_outage():
    """Better an unsorted candidate list than none: the agent can still judge names."""
    respx.post(NEARBY_URL).mock(
        return_value=httpx.Response(200, json={"places": [place()]})
    )
    respx.post(MATRIX_URL).mock(return_value=httpx.Response(500))
    found = await nearby(*ORIGIN, ["supermarket"], 800)
    assert len(found) == 1
    assert found[0].walk_min is None


async def test_empty_inputs_make_no_requests():
    assert await nearby(*ORIGIN, [], 800) == []
    assert await text_search("  ", *ORIGIN, 800) == []
