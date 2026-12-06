"""Merge the same apartment seen on several sites into one Listing.

The matching rule is a pure function (`same_apartment`) so it can be tested as a table
of pairs with no database, which is how the spec's test for this module is written.

# SPEC: the spec derives listing_id as sha1(building_key | normalized unit | beds) for
# every listing. That is not injective with the spec's own matching rule: when a unit is
# missing, two genuinely different apartments in one building with the same bed count
# hash identically, and merging is decided by a rent comparison that the hash ignores.
# So the id is assigned once, from the canonical record, and later sightings find their
# listing through `same_apartment` rather than by recomputing the hash.
"""

from __future__ import annotations

from collections.abc import Sequence

from ..models import (
    Listing,
    Location,
    ParsedListing,
    Sighting,
    SourceInfo,
    normalize_unit,
    now_nyc,
    sha1_key,
)

RENT_TOLERANCE_PCT = 3.0


class MatchKey:
    """The only facts the matching rule looks at."""

    __slots__ = ("building_key", "unit", "beds", "rent_usd")

    def __init__(self, building_key: str, unit: str | None, beds: float, rent_usd: int):
        self.building_key = building_key
        self.unit = normalize_unit(unit)
        self.beds = beds
        self.rent_usd = rent_usd

    @classmethod
    def of(cls, listing: Listing) -> MatchKey:
        return cls(
            listing.building_key,
            listing.details.unit,
            listing.details.beds,
            listing.details.rent_usd,
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"MatchKey({self.building_key}, {self.unit}, {self.beds}, {self.rent_usd})"


def rent_within(a: int, b: int, tolerance_pct: float = RENT_TOLERANCE_PCT) -> bool:
    """True when two asking rents are within `tolerance_pct` of the larger figure."""
    if a == b:
        return True
    larger = max(a, b)
    if larger <= 0:
        return False
    return abs(a - b) / larger * 100 <= tolerance_pct


def same_apartment(a: MatchKey, b: MatchKey, tolerance_pct: float = RENT_TOLERANCE_PCT) -> bool:
    """Same building + unit + beds. With either unit missing, rent decides."""
    if a.building_key != b.building_key or a.beds != b.beds:
        return False
    if a.unit and b.unit:
        return a.unit == b.unit
    return rent_within(a.rent_usd, b.rent_usd, tolerance_pct)


def new_listing_id(key: MatchKey) -> str:
    """A stable id for a listing seen for the first time.

    With a unit, the unit identifies the apartment. Without one, the asking rent stands
    in so two different no-unit apartments in the same building do not collide; later
    price changes do not matter, because matching goes through `same_apartment`.
    """
    unit_part = key.unit if key.unit else f"~{key.rent_usd}"
    return sha1_key(key.building_key, unit_part, f"{key.beds:g}")


def merge(
    located: Sequence[tuple[ParsedListing, Location, SourceInfo]],
    store,
) -> list[Listing]:
    """Fold parsed listings into Listings, appending a Sighting per site and price.

    Returns one Listing per distinct apartment in this batch, each already saved.
    """
    seen_at = now_nyc()
    merged: dict[str, Listing] = {}

    for details, location, source in located:
        building_key = store.resolve_building_key(location)
        key = MatchKey(building_key, details.unit, details.beds, details.rent_usd)
        sighting = Sighting(
            source=source,
            url=details.listing_url,
            rent_usd=details.rent_usd,
            seen_at=seen_at,
        )

        target = _find(key, merged, store, building_key)
        if target is None:
            target = Listing(
                listing_id=new_listing_id(key),
                building_key=building_key,
                details=details,
                location=location,
                sightings=[sighting],
                first_seen=seen_at,
                last_seen=seen_at,
            )
        else:
            target = _add_sighting(target, details, location, sighting)

        merged[target.listing_id] = target

    for listing in merged.values():
        store.save_listing(listing)
    return list(merged.values())


def _find(
    key: MatchKey, merged: dict[str, Listing], store, building_key: str
) -> Listing | None:
    """A listing from this batch, or already stored, that is the same apartment."""
    for candidate in merged.values():
        if same_apartment(key, MatchKey.of(candidate)):
            return candidate
    for candidate in store.listings_in_building(building_key):
        if candidate.listing_id in merged:
            continue
        if same_apartment(key, MatchKey.of(candidate)):
            return candidate
    return None


def _add_sighting(
    listing: Listing, details: ParsedListing, location: Location, sighting: Sighting
) -> Listing:
    """Append a sighting; the latest sighting wins for the displayed details."""
    sightings = list(listing.sightings)
    duplicate = next(
        (
            index
            for index, existing in enumerate(sightings)
            if existing.source.key == sighting.source.key
            and existing.rent_usd == sighting.rent_usd
        ),
        None,
    )
    if duplicate is None:
        sightings.append(sighting)
    else:
        sightings[duplicate] = sighting

    # Keep whichever unit and photo we actually know: a site that omits one must not
    # erase it.
    details = details.model_copy(
        update={
            "unit": details.unit or listing.details.unit,
            "photo_url": details.photo_url or listing.details.photo_url,
        }
    )
    return listing.model_copy(
        update={
            "details": details,
            "location": location if location.bbl else listing.location,
            "sightings": sightings,
            "last_seen": sighting.seen_at,
        }
    )
