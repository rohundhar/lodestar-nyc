"""The destination CLI, which stands in for the Settings page until phase 9."""

from __future__ import annotations

import httpx
import pytest
import respx

from rentsearch.cli import main
from rentsearch.geo.geocode import GEOSEARCH_URL, GOOGLE_GEOCODE_URL
from rentsearch.store import open_store
from rentsearch.tools import http
from tests.test_geocode import geosearch_hit, google


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)


def mock_geocode(found: bool = True):
    respx.get(GOOGLE_GEOCODE_URL).mock(
        return_value=httpx.Response(
            200, json=google() if found else google(status="ZERO_RESULTS")
        )
    )
    respx.get(GEOSEARCH_URL).mock(return_value=httpx.Response(200, json=geosearch_hit()))


@respx.mock
def test_adding_a_destination_geocodes_and_saves_it(capsys):
    mock_geocode()
    assert main(["destination", "add", "Campus", "2960 Broadway, New York, NY"]) == 0

    with open_store() as store:
        saved = store.destinations()
    assert [d.name for d in saved] == ["Campus"]
    assert saved[0].lat and saved[0].lng
    assert "Commute times appear after the next run." in capsys.readouterr().out


@respx.mock
def test_an_address_that_cannot_be_found_is_refused(capsys):
    """# SPEC: "each address is geocoded on save and refused if it can't be found"."""
    mock_geocode(found=False)
    assert main(["destination", "add", "Nowhere", "asdkjfh"]) == 1

    with open_store() as store:
        assert store.destinations() == []
    assert "could not find" in capsys.readouterr().err


@respx.mock
def test_listing_when_empty_explains_how_to_add_one(capsys):
    assert main(["destination", "list"]) == 0
    assert "no destinations yet" in capsys.readouterr().out


@respx.mock
def test_adding_the_same_name_twice_updates_rather_than_duplicates():
    mock_geocode()
    main(["destination", "add", "Campus", "2960 Broadway, New York, NY"])
    main(["destination", "add", "Campus", "116th St, New York, NY"])

    with open_store() as store:
        saved = store.destinations()
    assert len(saved) == 1
    assert saved[0].address == "116th St, New York, NY"


@respx.mock
def test_the_three_destination_limit_is_enforced(capsys):
    mock_geocode()
    for name in ("A", "B", "C"):
        assert main(["destination", "add", name, f"{name} Street, New York, NY"]) == 0
    assert main(["destination", "add", "D", "D Street, New York, NY"]) == 1
    assert "limit" in capsys.readouterr().err

    with open_store() as store:
        assert len(store.destinations()) == 3


@respx.mock
def test_removing_a_destination(capsys):
    mock_geocode()
    main(["destination", "add", "Campus", "2960 Broadway, New York, NY"])
    with open_store() as store:
        destination_id = store.destinations()[0].destination_id

    assert main(["destination", "remove", str(destination_id)]) == 0
    with open_store() as store:
        assert store.destinations() == []
