"""CSV exports, for looking at the data outside the dashboard.

One function per export name, each returning bytes the Admin page can offer as a
download. Flat tables: one row per thing, no nested JSON in a cell.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Iterable
from typing import Any

from .store import Store


def _csv(headers: list[str], rows: Iterable[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def _listings(store: Store) -> bytes:
    headers = [
        "listing_id", "address", "unit", "neighborhood", "borough", "rent_usd", "beds",
        "baths", "sqft", "no_fee", "sources", "listing_url", "flood_status",
        "flood_distance_m", "building_on_list", "open_violations", "nearest_subway",
        "subway_lines", "subway_walk_min", "grocery_walk_min", "westegg_neighborhood",
        "area_rent_usd", "diff_usd", "diff_pct", "verdict", "flags",
        "first_seen", "last_seen",
    ]

    def rows():
        for e in store.all_enriched():
            listing, building = e.listing, e.building
            places = e.environment.places if e.environment else {}
            subway = (places.get("subway") or [None])[0]
            grocery = (places.get("grocery") or [None])[0]
            flood = building.flood if building else None
            yield {
                "listing_id": listing.listing_id,
                "address": listing.location.formatted_address,
                "unit": listing.details.unit,
                "neighborhood": listing.location.neighborhood,
                "borough": listing.location.borough.name.title().replace("_", " ")
                if listing.location.borough
                else None,
                "rent_usd": listing.details.rent_usd,
                "beds": listing.details.beds,
                "baths": listing.details.baths,
                "sqft": listing.details.sqft,
                "no_fee": listing.details.no_fee,
                "sources": "; ".join(
                    sorted({s.source.label for s in listing.sightings})
                ),
                "listing_url": listing.details.listing_url,
                "flood_status": flood.status if flood else None,
                "flood_distance_m": round(flood.distance_to_nearest_m)
                if flood and flood.distance_to_nearest_m is not None
                else None,
                "building_on_list": building.rent_stab.building_on_list
                if building and building.rent_stab
                else None,
                "open_violations": building.violations.open_count
                if building and building.violations
                else None,
                "nearest_subway": subway.name if subway else None,
                "subway_lines": " ".join(subway.lines) if subway else None,
                "subway_walk_min": subway.walk_min if subway else None,
                "grocery_walk_min": grocery.walk_min if grocery else None,
                "westegg_neighborhood": e.comparison.westegg_neighborhood
                if e.comparison
                else None,
                "area_rent_usd": e.comparison.area_rent_usd if e.comparison else None,
                "diff_usd": e.comparison.diff_usd if e.comparison else None,
                "diff_pct": e.comparison.diff_pct if e.comparison else None,
                "verdict": e.report.verdict if e.report else None,
                "flags": "; ".join(f.code for f in e.report.flags) if e.report else None,
                "first_seen": listing.first_seen.isoformat(),
                "last_seen": listing.last_seen.isoformat(),
            }

    return _csv(headers, rows())


def _violations(store: Store) -> bytes:
    headers = [
        "listing_id", "address", "violation_id", "hazard_class", "is_open", "status",
        "issued_on", "inspected_on", "apartment", "in_listing_unit", "description",
    ]

    def rows():
        for e in store.all_enriched():
            if not e.building or not e.building.violations:
                continue
            in_unit = {v.violation_id for v in e.building.violations.in_listing_unit}
            for item in e.building.violations.items:
                yield {
                    "listing_id": e.listing.listing_id,
                    "address": e.listing.location.formatted_address,
                    "violation_id": item.violation_id,
                    "hazard_class": item.hazard_class,
                    "is_open": item.is_open,
                    "status": item.status,
                    "issued_on": item.issued_on.isoformat() if item.issued_on else None,
                    "inspected_on": item.inspected_on.isoformat()
                    if item.inspected_on
                    else None,
                    "apartment": item.apartment,
                    "in_listing_unit": item.violation_id in in_unit,
                    "description": item.description,
                }

    return _csv(headers, rows())


def _places(store: Store) -> bytes:
    headers = [
        "listing_id", "address", "category", "name", "walk_min", "walk_m", "lines",
        "why_kept", "method", "place_id",
    ]

    def rows():
        for e in store.all_enriched():
            if not e.environment:
                continue
            for category, found in e.environment.places.items():
                for place in found:
                    yield {
                        "listing_id": e.listing.listing_id,
                        "address": e.listing.location.formatted_address,
                        "category": category,
                        "name": place.name,
                        "walk_min": place.walk_min,
                        "walk_m": place.walk_m,
                        "lines": " ".join(place.lines),
                        "why_kept": place.why_kept,
                        "method": e.environment.method,
                        "place_id": place.place_id,
                    }

    return _csv(headers, rows())


def _commutes(store: Store) -> bytes:
    headers = [
        "listing_id", "address", "destination_id", "destination", "transit_min",
        "walk_min", "transfers", "lines", "depart_at", "computed_at",
    ]

    def rows():
        for e in store.all_enriched():
            for commute in e.commutes:
                yield {
                    "listing_id": e.listing.listing_id,
                    "address": e.listing.location.formatted_address,
                    "destination_id": commute.destination_id,
                    "destination": commute.destination_name,
                    "transit_min": commute.transit_min,
                    "walk_min": commute.walk_min,
                    "transfers": commute.transfers,
                    "lines": " ".join(commute.lines),
                    "depart_at": commute.depart_at.isoformat(),
                    "computed_at": commute.computed_at.isoformat(),
                }

    return _csv(headers, rows())


def _runs(store: Store) -> bytes:
    headers = [
        "run_id", "status", "started_at", "finished_at", "claude_cost_usd",
        "alerts", "parsed_listings", "listings", "scanned", "scan_errors", "errors",
    ]

    def rows():
        for run in store.runs(limit=1000):
            yield {
                "run_id": run.run_id,
                "status": run.status,
                "started_at": run.started_at.isoformat(),
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "claude_cost_usd": store.run_cost_usd(run.run_id),
                **{key: run.counts.get(key) for key in
                   ("alerts", "parsed_listings", "listings", "scanned", "scan_errors")},
                "errors": len(run.errors),
            }

    return _csv(headers, rows())


def _llm_costs(store: Store) -> bytes:
    headers = [
        "created_at", "run_id", "module", "model", "input_tokens", "output_tokens",
        "latency_ms", "ok", "cost_usd",
    ]
    return _csv(headers, store.llm_calls())


def _aliases(store: Store) -> bytes:
    """Also the upload format, so an export can be edited and put back."""
    headers = ["google_name", "westegg_name", "confidence", "source", "created_at"]
    return _csv(headers, store.all_neighborhood_aliases())


EXPORTS: dict[str, Callable[[Store], bytes]] = {
    "listings": _listings,
    "violations": _violations,
    "places": _places,
    "commutes": _commutes,
    "runs": _runs,
    "llm_costs": _llm_costs,
    "aliases": _aliases,
}


def export(name: str, store: Store) -> bytes:
    builder = EXPORTS.get(name)
    if builder is None:
        raise KeyError(f"no such export {name!r}; try one of {sorted(EXPORTS)}")
    return builder(store)
