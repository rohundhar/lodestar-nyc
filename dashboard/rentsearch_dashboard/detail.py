"""Everything known about one listing.

Shared by the map (where a listing becomes selected) and the listings table, so the two
can never drift apart.
"""

from __future__ import annotations

import streamlit as st
from rentsearch.api_models import ListingDetail

from . import components as ui


def render(detail: ListingDetail, compact: bool = False) -> None:
    row, enriched = detail.row, detail.enriched

    heading = row.address.split(",")[0] + (f" — {row.unit}" if row.unit else "")
    st.subheader(heading)
    if row.verdict:
        st.markdown(f"**{row.verdict}**")

    top = st.columns(4)
    top[0].metric("Rent", f"${row.rent_usd:,}")
    top[1].metric("Beds", "Studio" if row.beds == 0 else f"{row.beds:g}")
    top[2].metric(
        "vs. the area",
        ui.diff_label(row),
        help=enriched.comparison.note if enriched.comparison else None,
    )
    top[3].metric("Baths", f"{row.baths:g}" if row.baths else "—")

    if row.listing_url:
        st.markdown(f"[Open the listing]({row.listing_url})")

    ui.render_flags(row.flags)

    if enriched.report and (enriched.report.pros or enriched.report.cons):
        pros, cons = st.columns(2)
        with pros:
            st.markdown("**Pros**")
            for item in enriched.report.pros:
                st.markdown(f"- {item}")
        with cons:
            st.markdown("**Cons**")
            for item in enriched.report.cons:
                st.markdown(f"- {item}")

    building, environment, commute, comparison = st.tabs(
        ["Building", "Environment", "Commute", "Comparison"]
    )
    with building:
        building_panel(enriched)
    with environment:
        environment_panel(enriched)
    with commute:
        commute_panel(enriched)
    with comparison:
        comparison_panel(enriched)


def building_panel(enriched) -> None:
    scan = enriched.building
    if scan is None:
        st.caption("No building scan.")
        return

    flood = scan.flood
    st.markdown("**Flood risk**")
    if flood is None:
        st.caption("Not checked.")
    else:
        st.markdown(
            f"{ui.flood_label(flood.status, flood.distance_to_nearest_m)} — "
            f"{ui.FLOOD_HELP.get(flood.status, '')}"
        )
        for label, hit in (
            ("FEMA 2007 effective map", flood.effective_2007),
            ("FEMA 2015 preliminary map", flood.preliminary_2015),
        ):
            if hit is None:
                st.caption(f"{label}: not available")
                continue
            where = (
                f"zone {hit.zone_at_point}"
                if hit.in_sfha
                else (
                    f"{int(hit.distance_to_nearest_m)} m from zone {hit.nearest_zone}"
                    if hit.distance_to_nearest_m is not None
                    else "no data"
                )
            )
            st.caption(f"{label}: {where}")

    st.divider()
    st.markdown("**Rent stabilization**")
    if scan.rent_stab is None:
        st.caption("Not checked — the building list has not been built yet.")
    else:
        st.markdown(ui.stabilized_label(scan.rent_stab.building_on_list))
        st.caption(
            f"{scan.rent_stab.list_year} Rent Guidelines Board list, matched by "
            f"{scan.rent_stab.match_method}. The lists name buildings, not apartments: "
            f"a listing in a listed building is not necessarily stabilised."
        )

    st.divider()
    st.markdown("**Housing-code violations**")
    violations = scan.violations
    if violations is None:
        st.caption("Not checked.")
    else:
        counts = st.columns(3)
        counts[0].metric("Open now", violations.open_count)
        counts[1].metric("In this unit", len(violations.in_listing_unit))
        counts[2].metric(f"Last {violations.window_years} years", len(violations.items))
        if violations.counts_by_class:
            st.caption(
                "By hazard class: "
                + ", ".join(f"{k}: {v}" for k, v in sorted(violations.counts_by_class.items()))
                + " — class C is immediately hazardous."
            )
        if violations.items:
            st.dataframe(
                [
                    {
                        "Class": item.hazard_class,
                        "Open": "yes" if item.is_open else "no",
                        "Issued": item.issued_on.isoformat() if item.issued_on else "—",
                        "Apartment": item.apartment or "—",
                        "Status": item.status,
                        "Description": item.description,
                    }
                    for item in violations.items
                ],
                width="stretch",
                hide_index=True,
            )

    errors_panel(scan.errors)


def environment_panel(enriched) -> None:
    scan = enriched.environment
    if scan is None or not scan.places:
        st.caption("No environment scan.")
        return

    if scan.method == "fallback":
        st.warning(
            "These are the nearest raw search results — the agent could not vet them, "
            "so a chain shop may appear where a local one should."
        )

    for category in ui.CATEGORY_ORDER:
        found = scan.places.get(category) or []
        if not found:
            continue
        st.markdown(f"{ui.CATEGORY_GLYPH.get(category, '')} **{category.title()}**")
        st.dataframe(
            [
                {
                    "Name": place.name,
                    "Walk": ui.walk_label(place.walk_min, ui.badge_key(category)),
                    "Metres": place.walk_m,
                    "Lines": "/".join(place.lines) if place.lines else "",
                    "Why": place.why_kept or "",
                }
                for place in found
            ],
            width="stretch",
            hide_index=True,
        )

    errors_panel(scan.errors)


def commute_panel(enriched) -> None:
    if not enriched.commutes:
        st.caption(
            "No commute times. Add a destination on the Settings page; they appear "
            "after the next run."
        )
        return

    st.dataframe(
        [
            {
                "Destination": commute.destination_name,
                "How": "driving" if commute.mode == "drive" else "transit",
                "Door to door": ui.minutes_label(commute.transit_min),
                "Walking inside the trip": (
                    f"{commute.walk_min} min" if commute.walk_min is not None else "—"
                ),
                "Transfers": commute.transfers if commute.transfers is not None else "—",
                "Lines": " → ".join(commute.lines) if commute.lines else "—",
                "Distance": (
                    f"{commute.distance_m / 1000:.1f} km"
                    if commute.distance_m is not None
                    else "—"
                ),
                "Departing": ui.when(commute.depart_at),
            }
            for commute in enriched.commutes
        ],
        width="stretch",
        hide_index=True,
    )

    if any(c.mode == "drive" for c in enriched.commutes):
        st.caption(
            "“driving” means Google found no transit route at that departure time, so "
            "the figure is a drive. A walking time is never substituted."
        )
    if any(c.transit_min is None for c in enriched.commutes):
        st.caption("“no route” means neither transit nor driving produced a route.")


def comparison_panel(enriched) -> None:
    comparison = enriched.comparison
    if comparison is None:
        st.caption("No comparison.")
        return
    if comparison.area_rent_usd is None:
        st.caption(comparison.note or "No comparison available.")
        return

    columns = st.columns(3)
    columns[0].metric(
        f"This {comparison.bed_bucket}", f"${enriched.listing.details.rent_usd:,}"
    )
    columns[1].metric(
        f"{comparison.westegg_neighborhood} {comparison.statistic}",
        f"${comparison.area_rent_usd:,}",
    )
    columns[2].metric(
        "Difference",
        f"{comparison.diff_pct:+.1f}%",
        delta=f"${comparison.diff_usd:+,}",
        delta_color="inverse",  # cheaper than the area is good news
    )
    st.caption(comparison.note or "")
    if comparison.match_confidence == "low":
        st.warning(
            f"The match from “{enriched.listing.location.neighborhood}” to "
            f"“{comparison.westegg_neighborhood}” is low confidence, so treat this "
            f"comparison with care."
        )


def errors_panel(errors) -> None:
    if not errors:
        return
    with st.expander(f"{len(errors)} part(s) of this scan were incomplete"):
        for error in errors:
            st.markdown(f"- `{error.part}` — {error.message}")
