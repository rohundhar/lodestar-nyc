"""De-duplication, as the spec's table of pairs plus the store-backed merge."""

from __future__ import annotations

import pytest

from rentsearch.ingest.dedupe import (
    MatchKey,
    merge,
    new_listing_id,
    rent_within,
    same_apartment,
)
from rentsearch.models import ParsedListing, SourceInfo
from rentsearch.store import Store
from tests.conftest import sample_location, sample_source

BK = "1018670042"


def key(unit: str | None = "4B", beds: float = 1, rent: int = 3400, building: str = BK) -> MatchKey:
    return MatchKey(building, unit, beds, rent)


# ---------- the pure rule: a table of pairs ----------


@pytest.mark.parametrize(
    "a,b,merges,why",
    [
        # Unit spellings normalize to the same apartment.
        (key("4B"), key("Apt 4B"), True, "apt prefix"),
        (key("4B"), key("#4b"), True, "hash and case"),
        (key("4B"), key("Unit 4-B"), True, "unit prefix and hyphen"),
        (key("4B"), key("  4B  "), True, "whitespace"),
        # Different units are different apartments, however close the rent.
        (key("4B"), key("4C"), False, "different unit"),
        (key("4B", rent=3400), key("4C", rent=3400), False, "same rent, different unit"),
        # Either unit missing: rent within 3% decides.
        (key(None, rent=3400), key("4B", rent=3400), True, "2% apart would also merge"),
        (key(None, rent=3400), key(None, rent=3468), True, "exactly 2% apart"),
        (key(None, rent=3400), key("4B", rent=3230), False, "5% apart"),
        (key(None, rent=3400), key(None, rent=3230), False, "5% apart, both missing"),
        # Beds and building always have to agree.
        (key("4B", beds=1), key("4B", beds=2), False, "different beds"),
        (key("4B", building="a"), key("4B", building="b"), False, "different building"),
        (key(None, beds=1), key(None, beds=2), False, "different beds, no units"),
    ],
)
def test_same_apartment_table(a: MatchKey, b: MatchKey, merges: bool, why: str):
    assert same_apartment(a, b) is merges, why
    assert same_apartment(b, a) is merges, f"{why} (symmetric)"


@pytest.mark.parametrize(
    "a,b,within",
    [
        (3400, 3400, True),
        (3400, 3468, True),    # 1.96% of the larger
        (3400, 3505, True),    # 3.00%
        (3400, 3520, False),   # 3.41%
        (3400, 3230, False),   # 5.00%
    ],
)
def test_rent_within_three_percent(a: int, b: int, within: bool):
    assert rent_within(a, b) is within


def test_listing_id_distinguishes_two_unitless_apartments():
    """# SPEC: sha1(building|unit|beds) collides here, because unit is empty for both."""
    a = new_listing_id(key(None, rent=3400))
    b = new_listing_id(key(None, rent=5200))
    assert a != b


def test_listing_id_is_deterministic():
    assert new_listing_id(key("4B")) == new_listing_id(key("Apt 4b"))


# ---------- the store-backed merge ----------


def listing(unit: str | None = "4B", rent: int = 3400, beds: float = 1) -> ParsedListing:
    return ParsedListing(
        street_address="305 W 98th St", unit=unit, rent_usd=rent, beds=beds
    )


def unknown_source() -> SourceInfo:
    return SourceInfo(
        key="corcoran.com", label="Corcoran Alerts", known=False, sender="a@corcoran.com"
    )


def test_one_apartment_on_two_sites_becomes_one_listing_with_two_sightings(store: Store):
    merged = merge(
        [
            (listing(), sample_location(), sample_source()),
            (listing(unit="Apt 4B"), sample_location(), unknown_source()),
        ],
        store,
    )
    assert len(merged) == 1
    assert {s.source.key for s in merged[0].sightings} == {"streeteasy", "corcoran.com"}


def test_two_units_in_one_building_stay_separate_but_share_a_building_key(store: Store):
    merged = merge(
        [
            (listing(unit="4B"), sample_location(), sample_source()),
            (listing(unit="7C", rent=4100), sample_location(), sample_source()),
        ],
        store,
    )
    assert len(merged) == 2
    assert len({l.building_key for l in merged}) == 1


def test_a_price_change_appends_a_sighting_rather_than_a_listing(store: Store):
    merge([(listing(rent=3400), sample_location(), sample_source())], store)
    again = merge([(listing(rent=3300), sample_location(), sample_source())], store)
    assert len(again) == 1
    assert len(again[0].sightings) == 2
    assert again[0].details.rent_usd == 3300, "latest sighting wins"


def test_re_running_the_same_batch_adds_nothing(store: Store):
    batch = [(listing(), sample_location(), sample_source())]
    first = merge(batch, store)
    second = merge(batch, store)
    assert first[0].listing_id == second[0].listing_id
    assert len(store.all_listings()) == 1
    assert len(second[0].sightings) == 1, "same site, same price: not a new sighting"


def test_a_site_that_omits_the_unit_does_not_erase_it(store: Store):
    merge([(listing(unit="4B"), sample_location(), sample_source())], store)
    merged = merge([(listing(unit=None), sample_location(), unknown_source())], store)
    assert merged[0].details.unit == "4B"


def test_a_site_that_omits_the_photo_does_not_erase_it(store: Store):
    photo = "https://photos.zillowstatic.com/fp/abc-sc_576_384.png"
    with_photo = ParsedListing(**listing().model_dump(exclude={"photo_url"}), photo_url=photo)
    merge([(with_photo, sample_location(), sample_source())], store)
    merged = merge([(listing(), sample_location(), unknown_source())], store)
    assert str(merged[0].details.photo_url) == photo


def test_merge_persists_every_listing(store: Store):
    merge(
        [
            (listing(unit="4B"), sample_location(), sample_source()),
            (listing(unit="7C", rent=4100), sample_location(), sample_source()),
        ],
        store,
    )
    assert len(store.all_listings()) == 2


def test_listings_without_a_bbl_still_merge_across_sites(store: Store):
    """The building_key resolution must hold the two sightings together."""
    merged = merge(
        [
            (listing(), sample_location(bbl=None), sample_source()),
            (listing(), sample_location(), unknown_source()),
        ],
        store,
    )
    assert len(merged) == 1
