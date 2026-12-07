"""Rent vs. the neighborhood: bed buckets, name matching, and the diff arithmetic."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rentsearch import llm
from rentsearch.scans.comparison import (
    NeighborhoodMatch,
    bed_bucket,
    compare,
)
from rentsearch.store import Store
from rentsearch.tools import westegg
from rentsearch.tools.westegg import AreaRent, validate_rows
from tests.conftest import sample_listing, sample_location

STATIC = Path(__file__).parent / "fixtures" / "static"
MODULE = "neighborhood_match"


@pytest.fixture(autouse=True)
def _fresh_map_cache():
    westegg._load.cache_clear()
    yield
    westegg._load.cache_clear()


def listing_in(neighborhood: str | None, rent: int = 3400, beds: float = 1, borough="1"):
    return sample_listing(
        details=sample_listing().details.model_copy(
            update={"rent_usd": rent, "beds": beds}
        ),
        location=sample_location(neighborhood=neighborhood, borough=borough),
    )


# ---------- bed buckets ----------


@pytest.mark.parametrize(
    "beds,bucket",
    [
        (0, None),       # studio: out of scope
        (0.5, None),
        (1, "1BR"),
        (1.5, "1BR"),    # fractional beds round down
        (2, "2BR"),
        (2.5, "2BR"),
        (3, "3+BR"),
        (4, "3+BR"),
        (6, "3+BR"),
    ],
)
def test_bed_bucket(beds: float, bucket):
    assert bed_bucket(beds) == bucket


# ---------- the map itself ----------


def test_the_map_reads_rents_and_names():
    rent_map = westegg.load_map(STATIC)
    assert rent_map.period == "Q3 2026"
    assert rent_map.statistic == "median"
    assert rent_map.rent("Upper West Side", "1BR").rent_usd == 3800
    assert rent_map.rent("upper  west side!", "1BR").rent_usd == 3800, "name key is loose"
    assert rent_map.rent("Upper West Side", "3+BR").rent_usd == 7600
    assert rent_map.rent("Nowhere", "1BR") is None


def test_names_can_be_limited_to_one_borough():
    rent_map = westegg.load_map(STATIC)
    brooklyn = rent_map.names("Brooklyn")
    assert "Williamsburg" in brooklyn
    assert "Upper West Side" not in brooklyn
    assert len(rent_map.names()) > len(brooklyn)


def test_the_contract_check_catches_a_bad_capture():
    good = AreaRent(
        neighborhood="A", area="Manhattan", bed_bucket="1BR", rent_usd=3000,
        statistic="median", period="Q3 2026",
    )
    assert validate_rows([good]) == []
    assert validate_rows([]) == ["no rows"]
    # Outside the map legend.
    assert validate_rows([good.model_copy(update={"rent_usd": 250})])
    # A repeated (neighborhood, bucket) pair.
    assert validate_rows([good, good])


# ---------- the alias path ----------


async def test_an_exact_name_match_needs_no_model(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side"), static_dir=STATIC)
    assert result.match_method == "alias"
    assert result.westegg_neighborhood == "Upper West Side"
    assert fake_llm.calls == [], "an exact match must not cost a Claude call"


async def test_a_remembered_answer_is_reused(fake_llm: llm.FakeLLM, store: Store):
    store.save_neighborhood_alias("Clinton", "Hell's Kitchen", "high", "claude")
    result = await compare(listing_in("Clinton"), store=store, static_dir=STATIC)

    assert result.match_method == "alias"
    assert result.westegg_neighborhood == "Hell's Kitchen"
    assert result.area_rent_usd == 4100
    assert fake_llm.calls == []


async def test_a_remembered_none_is_not_asked_again(fake_llm: llm.FakeLLM, store: Store):
    store.save_neighborhood_alias("Atlantis", None, "low", "claude")
    result = await compare(listing_in("Atlantis"), store=store, static_dir=STATIC)
    assert result.westegg_neighborhood is None
    assert fake_llm.calls == []


# ---------- the Claude path ----------


async def test_claude_matches_a_synonym_and_the_answer_is_remembered(
    fake_llm: llm.FakeLLM, store: Store
):
    fake_llm.put(
        MODULE, "default",
        NeighborhoodMatch(westegg_name="Hell's Kitchen", confidence="high"),
    )
    result = await compare(listing_in("Clinton", rent=4500), store=store, static_dir=STATIC)

    assert result.match_method == "claude"
    assert result.match_confidence == "high"
    assert result.westegg_neighborhood == "Hell's Kitchen"
    # Asked once, ever.
    assert store.get_neighborhood_alias("Clinton") == ("Hell's Kitchen", "high")

    again = await compare(listing_in("Clinton", rent=4500), store=store, static_dir=STATIC)
    assert again.match_method == "alias"
    assert len(fake_llm.calls) == 1


async def test_claude_saying_none_is_recorded_as_no_match(
    fake_llm: llm.FakeLLM, store: Store
):
    fake_llm.put(MODULE, "default", NeighborhoodMatch(westegg_name="none", confidence="low"))
    result = await compare(listing_in("Some Tiny Pocket"), store=store, static_dir=STATIC)

    assert result.westegg_neighborhood is None
    assert result.match_method == "claude"
    assert result.diff_pct is None
    assert "no matching neighborhood" in result.note
    assert store.get_neighborhood_alias("Some Tiny Pocket") == (None, "low")


async def test_an_invented_neighborhood_name_is_rejected(
    fake_llm: llm.FakeLLM, store: Store
):
    """The model must choose from the list it was given."""
    fake_llm.put(
        MODULE, "default", NeighborhoodMatch(westegg_name="Atlantis Heights", confidence="high")
    )
    result = await compare(listing_in("Clinton"), store=store, static_dir=STATIC)
    assert result.westegg_neighborhood is None
    assert result.match_confidence == "low"


async def test_a_low_confidence_match_is_marked_as_such(fake_llm: llm.FakeLLM, store: Store):
    """The dashboard shows a "?" for these."""
    fake_llm.put(
        MODULE, "default", NeighborhoodMatch(westegg_name="Park Slope", confidence="low")
    )
    result = await compare(
        listing_in("Greenwood Heights", borough="3"), store=store, static_dir=STATIC
    )
    assert result.match_confidence == "low"
    assert result.westegg_neighborhood == "Park Slope"


async def test_the_model_only_sees_names_from_the_listings_borough(
    fake_llm: llm.FakeLLM, store: Store
):
    fake_llm.put(
        MODULE, "default", NeighborhoodMatch(westegg_name="Williamsburg", confidence="high")
    )
    await compare(listing_in("East Williamsburg", borough="3"), store=store, static_dir=STATIC)
    assert fake_llm.calls[0]["module"] == MODULE


async def test_a_claude_failure_is_not_fatal(fake_llm: llm.FakeLLM, store: Store):
    fake_llm.put(MODULE, "default", RuntimeError("anthropic is down"))
    result = await compare(listing_in("Clinton"), store=store, static_dir=STATIC)
    assert result.match_method == "none"
    assert result.area_rent_usd is None


# ---------- the arithmetic ----------


async def test_a_below_market_listing(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side", rent=3400), static_dir=STATIC)
    assert result.area_rent_usd == 3800
    assert result.diff_usd == -400
    assert result.diff_pct == pytest.approx(-10.5)


async def test_an_above_market_listing(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side", rent=4500), static_dir=STATIC)
    assert result.diff_usd == 700
    assert result.diff_pct == pytest.approx(18.4)


async def test_an_exactly_at_market_listing(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side", rent=3800), static_dir=STATIC)
    assert result.diff_usd == 0
    assert result.diff_pct == 0.0


async def test_the_percentage_keeps_one_decimal(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side", rent=3833), static_dir=STATIC)
    assert result.diff_pct == pytest.approx(0.9)


async def test_a_two_bedroom_uses_the_two_bedroom_figure(fake_llm: llm.FakeLLM):
    result = await compare(
        listing_in("Upper West Side", rent=5000, beds=2), static_dir=STATIC
    )
    assert result.bed_bucket == "2BR"
    assert result.area_rent_usd == 5400


# ---------- what the map cannot answer ----------


async def test_a_studio_gets_no_comparison(fake_llm: llm.FakeLLM):
    """# SPEC: the heatmap has no studio data, so this is out of scope by design."""
    result = await compare(listing_in("Upper West Side", beds=0), static_dir=STATIC)
    assert result.bed_bucket is None
    assert result.area_rent_usd is None
    assert result.diff_pct is None
    assert "no studio figures" in result.note
    assert fake_llm.calls == []


async def test_a_bucket_the_map_lacks_for_that_neighborhood(fake_llm: llm.FakeLLM):
    """Washington Heights has only a 1BR figure in the fixture."""
    result = await compare(
        listing_in("Washington Heights", rent=5000, beds=3), static_dir=STATIC
    )
    assert result.westegg_neighborhood == "Washington Heights"
    assert result.area_rent_usd is None
    assert "no 3+BR figure" in result.note


async def test_a_listing_with_no_google_neighborhood(fake_llm: llm.FakeLLM):
    result = await compare(listing_in(None), static_dir=STATIC)
    assert result.match_method == "none"
    assert result.area_rent_usd is None


async def test_a_missing_map_file_is_reported_not_raised(fake_llm: llm.FakeLLM, tmp_path: Path):
    result = await compare(listing_in("Upper West Side"), static_dir=tmp_path)
    assert result.match_method == "none"
    assert "capture_westegg" in result.note


# ---------- labelling ----------


async def test_every_comparison_names_its_source_and_period(fake_llm: llm.FakeLLM):
    result = await compare(listing_in("Upper West Side"), static_dir=STATIC)
    assert result.note == "West Egg Development heatmap, Q3 2026"
    assert result.period == "Q3 2026"
    assert result.statistic == "median"


# ---------- the boundary path ----------


def _square(name: str, lat: float, lng: float, half: float = 0.004) -> dict:
    ring = [[lng - half, lat - half], [lng + half, lat - half], [lng + half, lat + half],
            [lng - half, lat + half], [lng - half, lat - half]]
    return {"type": "Feature", "properties": {"name": name, "borough": "Manhattan"},
            "geometry": {"type": "Polygon", "coordinates": [ring]}}


@pytest.fixture
def with_outlines(tmp_path: Path) -> Path:
    """The fixture table, plus outlines: Hell's Kitchen drawn around the sample address
    (really on the Upper West Side), so a coordinate match is unmistakable."""
    static = tmp_path / "static"
    static.mkdir()
    table = (STATIC / westegg.WESTEGG_RENTS_CSV).read_text().splitlines()
    rows = ["neighborhood,area,bed_bucket,rent_usd,statistic,period,captured_at,method,comps"]
    rows += [line + (",in_boundary,44" if line.startswith("Hell's Kitchen") else ",manual,")
             for line in (r.rsplit(",", 1)[0] for r in table[1:])]
    (static / westegg.WESTEGG_RENTS_CSV).write_text("\n".join(rows) + "\n")
    location = sample_location()
    outlines = {"type": "FeatureCollection", "features": [
        _square("Hell's Kitchen", location.lat, location.lng),
        _square("Nowhere Special", 40.60, -73.95),
    ]}
    (static / westegg.WESTEGG_BOUNDARIES).write_text(json.dumps(outlines))
    westegg._load_outlines.cache_clear()
    yield static
    westegg._load_outlines.cache_clear()


async def test_inside_an_outline_matches_by_coordinates(
    fake_llm: llm.FakeLLM, with_outlines: Path
):
    """No Google name needed -- and the outline beats the name when they disagree."""
    for google_name in (None, "Upper West Side"):
        result = await compare(listing_in(google_name, rent=4510), static_dir=with_outlines)
        assert result.match_method == "boundary"
        assert result.westegg_neighborhood == "Hell's Kitchen"
        assert result.match_confidence is None
        assert result.area_rent_usd == 4100
        assert result.diff_pct == 10.0
        assert "median of 44 rented 1BR listings in Hell's Kitchen" in result.note
        assert (result.area_comps, result.area_method) == (44, "in_boundary")
    assert fake_llm.calls == []


async def test_outside_every_outline_falls_back_to_names(
    fake_llm: llm.FakeLLM, with_outlines: Path
):
    listing = listing_in("Upper West Side")
    listing.location.lat, listing.location.lng = 40.70, -73.80   # in no outline
    result = await compare(listing, static_dir=with_outlines)
    assert result.match_method == "alias"
    assert result.westegg_neighborhood == "Upper West Side"
    assert result.note == "West Egg Development heatmap, Q3 2026", "a manual row says no more"
    assert (result.area_comps, result.area_method) == (None, "")


async def test_an_outline_with_no_rents_falls_back_to_names(
    fake_llm: llm.FakeLLM, with_outlines: Path
):
    listing = listing_in("Upper West Side")
    listing.location.lat, listing.location.lng = 40.60, -73.95   # "Nowhere Special"
    result = await compare(listing, static_dir=with_outlines)
    assert result.match_method == "alias"
