"""HPD violations, rent stabilization, and the building scan that composes them."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from rentsearch.models import Violation
from rentsearch.scans.building import building_scan, is_cacheable
from rentsearch.tools import hpd, rent_stab
from rentsearch.tools.hpd import DATASET_URL, in_unit, violations
from rentsearch.tools.http import HttpError
from rentsearch.tools import http
from tests.conftest import sample_listing, sample_location

STATIC = Path(__file__).parent / "fixtures" / "static"
SINCE = date(2021, 12, 4)
BBL = "1018670042"


@pytest.fixture(autouse=True)
def _instant_backoff_and_fresh_caches(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(http, "BACKOFF_MULTIPLIER", 0)
    rent_stab._load.cache_clear()
    yield
    rent_stab._load.cache_clear()


def row(
    violation_id: str = "10013160",
    hazard: str = "B",
    status: str = "Open",
    issued: str = "2025-06-01T00:00:00.000",
    apartment: str | None = "4B",
    current: str = "NOT COMPLIED WITH",
) -> dict:
    return {
        "violationid": violation_id,
        "bbl": BBL,
        "class": hazard,
        "violationstatus": status,
        "currentstatus": current,
        "novissueddate": issued,
        "inspectiondate": "2025-05-28T00:00:00.000",
        "novdescription": "§ 27-2005 ADM CODE REPAIR THE BROKEN WINDOW",
        "apartment": apartment,
    }


# ---------- HPD ----------


@respx.mock
async def test_the_query_filters_by_bbl_and_the_window():
    route = respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=[row()]))
    await violations(BBL, SINCE)
    where = dict(route.calls[0].request.url.params)["$where"]
    assert f"bbl='{BBL}'" in where
    assert "OPEN" in where.upper()
    assert SINCE.isoformat() in where


@respx.mock
async def test_real_recorded_rows_parse():
    """Against the shapes the live dataset actually returns."""
    import json

    recorded = json.loads(
        (Path(__file__).parent / "fixtures" / "api" / "hpd_sample_rows.json").read_text()
    )
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=recorded))
    items = await violations(BBL, SINCE)

    assert len(items) == len(recorded)
    assert {v.hazard_class for v in items} <= {"A", "B", "C", "I"}
    assert any(v.is_open for v in items)
    assert all(v.violation_id for v in items)
    assert all(v.issued_on is not None for v in items)


@respx.mock
async def test_open_and_closed_are_distinguished():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                row("1", status="Open"),
                row("2", status="Close", current="VIOLATION CLOSED"),
            ],
        )
    )
    items = await violations(BBL, SINCE)
    assert [v.is_open for v in items] == [True, False] or [v.is_open for v in items] == [
        False,
        True,
    ]
    assert sum(v.is_open for v in items) == 1


@respx.mock
async def test_newest_first():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                row("old", issued="2022-01-01T00:00:00.000"),
                row("new", issued="2026-01-01T00:00:00.000"),
            ],
        )
    )
    assert [v.violation_id for v in await violations(BBL, SINCE)] == ["new", "old"]


@respx.mock
async def test_an_unexpected_hazard_class_is_skipped_not_fatal():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(200, json=[row("1", hazard="Z"), row("2", hazard="C")])
    )
    items = await violations(BBL, SINCE)
    assert [v.violation_id for v in items] == ["2"]


@respx.mock
async def test_a_missing_date_does_not_drop_the_violation():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(200, json=[row(issued=None)])
    )
    items = await violations(BBL, SINCE)
    assert len(items) == 1 and items[0].issued_on is None


async def test_no_bbl_means_no_query():
    assert await violations("", SINCE) == []


@respx.mock
async def test_a_server_error_surfaces_as_retryable():
    respx.get(DATASET_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(HttpError) as exc:
        await violations(BBL, SINCE)
    assert exc.value.retryable is True


@pytest.mark.parametrize(
    "apartment,unit,matches",
    [
        ("4B", "4B", True),
        ("4B", "Apt 4B", True),
        ("4-B", "#4b", True),
        ("4B", "7C", False),
        (None, "4B", False),
        ("4B", None, False),
    ],
)
def test_in_unit_matching(apartment, unit, matches):
    items = [Violation(
        violation_id="1", hazard_class="C", is_open=True, status="x",
        description="y", apartment=apartment,
    )]
    assert bool(in_unit(items, unit)) is matches


# ---------- rent stabilization ----------


def test_a_bbl_hit_is_reported_as_such():
    result = rent_stab.lookup(BBL, "anything", static_dir=STATIC)
    assert result.building_on_list is True
    assert result.match_method == "bbl"
    assert result.list_year == 2026


def test_an_address_match_is_the_fallback_when_the_bbl_is_unknown():
    result = rent_stab.lookup(None, "120 W 97th Street, New York, NY", static_dir=STATIC)
    assert result.building_on_list is True
    assert result.match_method == "address"


def test_an_address_spelling_difference_still_matches():
    result = rent_stab.lookup(None, "42-15 Crescent St", static_dir=STATIC)
    assert result.building_on_list is True


def test_a_building_absent_from_the_list_is_unknown_not_false():
    """The lists are incomplete, so absence is not proof of no stabilized units."""
    result = rent_stab.lookup("9999999999", "1 Nowhere Pl", static_dir=STATIC)
    assert result.building_on_list is None
    assert result.match_method == "none"


def test_an_unrelated_address_does_not_fuzzy_match():
    result = rent_stab.lookup(None, "852 Fifth Avenue, New York, NY", static_dir=STATIC)
    assert result.match_method == "none"


def test_a_missing_list_file_raises_for_the_scan_to_catch(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        rent_stab.lookup(BBL, "x", static_dir=tmp_path)


# ---------- the composed scan ----------


@respx.mock
async def test_a_full_scan_fills_all_three_parts():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(200, json=[row("1", hazard="C", status="Open")])
    )
    scan = await building_scan(sample_listing(), static_dir=STATIC)

    assert scan.errors == []
    assert scan.flood.status == "neither"          # the UWS fixture point
    assert scan.rent_stab.building_on_list is True
    assert scan.violations.open_count == 1
    assert scan.violations.counts_by_class == {"C": 1}
    assert scan.violations.window_years == 5
    assert is_cacheable(scan) is True


@respx.mock
async def test_violations_in_the_listings_own_unit_are_singled_out():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(
            200,
            json=[row("1", apartment="4B"), row("2", apartment="7C")],
        )
    )
    scan = await building_scan(sample_listing(), static_dir=STATIC)
    assert [v.violation_id for v in scan.violations.in_listing_unit] == ["1"]
    assert len(scan.violations.items) == 2


@respx.mock
async def test_an_hpd_outage_still_returns_flood_and_stabilization():
    """One failed lookup must not cost the other two."""
    respx.get(DATASET_URL).mock(return_value=httpx.Response(503))
    scan = await building_scan(sample_listing(), static_dir=STATIC)

    assert scan.violations is None
    assert scan.flood is not None
    assert scan.rent_stab is not None
    assert [e.part for e in scan.errors] == ["hpd"]
    assert scan.errors[0].retryable is True


@respx.mock
async def test_a_retryable_failure_is_not_cached():
    """# SPEC: otherwise one 503 poisons the building cache for 30 days."""
    respx.get(DATASET_URL).mock(return_value=httpx.Response(503))
    scan = await building_scan(sample_listing(), static_dir=STATIC)
    assert is_cacheable(scan) is False


@respx.mock
async def test_a_permanent_failure_is_cacheable():
    respx.get(DATASET_URL).mock(return_value=httpx.Response(404))
    scan = await building_scan(sample_listing(), static_dir=STATIC)
    assert [e.part for e in scan.errors] == ["hpd"]
    assert is_cacheable(scan) is True


@respx.mock
async def test_missing_static_files_are_reported_per_part(tmp_path: Path):
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=[]))
    scan = await building_scan(sample_listing(), static_dir=tmp_path)

    assert {e.part for e in scan.errors} == {"flood:2007", "flood:2015", "rent_stab"}
    assert scan.violations is not None, "HPD still worked"
    assert scan.rent_stab is None


@respx.mock
async def test_a_listing_in_a_flood_zone_is_detected():
    respx.get(DATASET_URL).mock(return_value=httpx.Response(200, json=[]))
    red_hook = sample_listing(
        location=sample_location(lat=40.6750, lng=-74.0125, bbl="3011560033")
    )
    scan = await building_scan(red_hook, static_dir=STATIC)
    assert scan.flood.status == "both_maps"


@respx.mock
async def test_the_items_list_is_capped_but_counts_are_not():
    respx.get(DATASET_URL).mock(
        return_value=httpx.Response(
            200, json=[row(str(i), hazard="A", status="Open") for i in range(250)]
        )
    )
    scan = await building_scan(sample_listing(), static_dir=STATIC)
    assert len(scan.violations.items) == 200
    assert scan.violations.open_count == 250
    assert scan.violations.counts_by_class == {"A": 250}


# ---------- address normalization and the house-number guard ----------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("305 W 98th St, New York, NY 10025, USA", "305 west 98th street"),
        ("120 W 97th Street", "120 west 97th street"),
        ("42-15 Crescent St", "42 15 crescent street"),
        ("1 Wall St", "1 wall street"),
        ("350 Fifth Ave", "350 fifth avenue"),
        ("9 E 8th Blvd", "9 east 8th boulevard"),
        ("", ""),
    ],
)
def test_normalize_street(raw: str, expected: str):
    assert rent_stab.normalize_street(raw) == expected


def test_two_different_buildings_on_one_street_never_match():
    """token_set_ratio is generous; the house number has to agree."""
    # 305 W 98th St is in the fixture list; 307 is not.
    assert rent_stab.lookup(None, "307 W 98th St, New York, NY", static_dir=STATIC
                            ).match_method == "none"
    assert rent_stab.lookup(None, "305 W 98th St, New York, NY", static_dir=STATIC
                            ).match_method == "address"


def test_street_type_spelling_does_not_decide_a_match():
    """The list says "120 W 97th Street"; Google says "St"."""
    assert rent_stab.lookup(None, "120 W 97th St, New York, NY 10025, USA",
                            static_dir=STATIC).building_on_list is True


def test_a_replaced_list_file_takes_effect(tmp_path: Path):
    target = tmp_path / rent_stab.RENT_STABILIZED_CSV
    target.write_text("bbl,address,list_year\n")
    assert rent_stab.lookup(BBL, "x", static_dir=tmp_path).building_on_list is None

    target.write_text(f"bbl,address,list_year\n{BBL},305 W 98th St,2026\n")
    assert rent_stab.lookup(BBL, "x", static_dir=tmp_path).building_on_list is True
