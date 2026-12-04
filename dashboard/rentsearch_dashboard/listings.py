"""The listings table: filters, the table itself, and a detail view per listing."""

from __future__ import annotations

import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingDetail, ListingFilters, ListingRow

from . import components as ui

SORT_LABELS = {
    "first_seen": "Newest first",
    "rent": "Rent",
    "diff_pct": "% vs. the area",
    "subway_walk": "Walk to the subway",
    "commute": "Longest commute",
}


def _filters() -> ListingFilters:
    """The sidebar. Every option is drawn from values actually present in the data."""
    options = api.filter_options()
    destinations = api.list_destinations()

    with st.sidebar:
        st.header("Filters")

        beds = st.multiselect(
            "Bedrooms",
            options=options.beds,
            format_func=lambda b: "Studio" if b == 0 else f"{b:g} bed",
            help="Studios have no price comparison: the rent map has no studio figures.",
        )

        rent_min, rent_max = options.rent_min or 0, options.rent_max or 10_000
        rent = st.slider(
            "Rent", min_value=rent_min, max_value=rent_max,
            value=(rent_min, rent_max), step=50, format="$%d",
        ) if rent_max > rent_min else (rent_min, rent_max)

        neighborhoods = st.multiselect("Neighborhood", options=options.neighborhoods)

        st.subheader("Getting around")
        max_subway = st.slider("Max walk to the subway (min)", 0, 40, 40)
        max_commute = st.slider("Max commute (min)", 0, 120, 120) if destinations else 120
        if not destinations:
            st.caption("Add a destination on the Settings page to filter by commute.")

        st.subheader("The building")
        hide_flood = st.checkbox(
            "Hide flood zones",
            help="Hides anything in a zone on either the 2007 or the 2015 map.",
        )
        stabilized_only = st.checkbox(
            "Rent-stabilized buildings only",
            help="The lists name buildings, not apartments, and are known to be "
                 "incomplete — so this also hides buildings we simply have no record for.",
        )

        st.subheader("Order")
        sort_by = st.selectbox(
            "Sort by", options=list(SORT_LABELS), format_func=SORT_LABELS.get
        )
        descending = st.radio(
            "Direction", options=[True, False],
            format_func=lambda d: "High to low" if d else "Low to high",
            horizontal=True,
        )

    return ListingFilters(
        beds=beds or None,
        rent_min=rent[0] if rent[0] != rent_min else None,
        rent_max=rent[1] if rent[1] != rent_max else None,
        max_subway_min=max_subway if max_subway < 40 else None,
        max_commute_min=max_commute if max_commute < 120 else None,
        hide_flood_zone=hide_flood,
        stabilized_only=stabilized_only,
        neighborhoods=neighborhoods or None,
        sort_by=sort_by,
        descending=bool(descending),
    )


def _table(rows: list[ListingRow]) -> None:
    destinations = api.list_destinations()

    table = []
    for row in rows:
        record = {
            "": ui.flags_label(row.flags),
            "Address": row.address.split(",")[0] + (f" #{row.unit}" if row.unit else ""),
            "Neighborhood": row.neighborhood or "—",
            "Rent": f"${row.rent_usd:,}",
            "Beds": "Studio" if row.beds == 0 else f"{row.beds:g}",
            "vs. area": ui.diff_label(row),
            "Flood": ui.flood_label(row.flood_status, row.flood_distance_m),
            "Stabilized": {True: "Yes", False: "No", None: "?"}[row.building_on_list],
            "Subway": (
                f"{row.nearest_subway} ({'/'.join(row.subway_lines)})"
                if row.nearest_subway else "—"
            ),
            "Walk": ui.walk_label(row.subway_walk_min),
            "Grocery": ui.walk_label(row.grocery_walk_min, "grocery"),
        }
        for destination in destinations:
            record[destination.name] = ui.minutes_label(
                row.commute_min.get(destination.destination_id)
            )
        record["Source"] = ", ".join(row.source_labels)
        record["Seen"] = ui.when(row.first_seen)
        table.append(record)

    st.dataframe(table, width="stretch", hide_index=True)


def _detail(detail: ListingDetail) -> None:
    row, enriched = detail.row, detail.enriched

    st.subheader(row.address.split(",")[0] + (f" — {row.unit}" if row.unit else ""))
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
        _building_panel(enriched)
    with environment:
        _environment_panel(enriched)
    with commute:
        _commute_panel(enriched)
    with comparison:
        _comparison_panel(enriched)


def _building_panel(enriched) -> None:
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
                f"zone {hit.zone_at_point}" if hit.in_sfha
                else (
                    f"{int(hit.distance_to_nearest_m)} m from zone {hit.nearest_zone}"
                    if hit.distance_to_nearest_m is not None else "no data"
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
            f"{scan.rent_stab.list_year} Rent Guidelines Board list, "
            f"matched by {scan.rent_stab.match_method}. The lists name buildings, not "
            f"apartments: a listing in a listed building is not necessarily stabilised."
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
                width="stretch", hide_index=True,
            )

    _errors(scan.errors)


def _environment_panel(enriched) -> None:
    scan = enriched.environment
    if scan is None or not scan.places:
        st.caption("No environment scan.")
        return

    if scan.method == "fallback":
        st.warning(
            "These are the nearest raw search results — the agent could not vet them, "
            "so a chain shop may appear where a local one should."
        )

    for category in ("grocery", "subway", "coffee", "deli", "park", "library"):
        found = scan.places.get(category) or []
        if not found:
            continue
        st.markdown(f"**{category.title()}**")
        st.dataframe(
            [
                {
                    "Name": place.name,
                    "Walk": ui.walk_label(
                        place.walk_min, "grocery" if category == "grocery"
                        else "library" if category == "library" else "default"
                    ),
                    "Metres": place.walk_m,
                    "Lines": "/".join(place.lines) if place.lines else "",
                    "Why": place.why_kept or "",
                }
                for place in found
            ],
            width="stretch", hide_index=True,
        )

    _errors(scan.errors)


def _commute_panel(enriched) -> None:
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
                "Transit": ui.minutes_label(commute.transit_min),
                "Walking inside the trip": (
                    f"{commute.walk_min} min" if commute.walk_min is not None else "—"
                ),
                "Transfers": commute.transfers if commute.transfers is not None else "—",
                "Lines": " → ".join(commute.lines) if commute.lines else "—",
                "Departing": ui.when(commute.depart_at),
            }
            for commute in enriched.commutes
        ],
        width="stretch", hide_index=True,
    )
    if any(c.transit_min is None for c in enriched.commutes):
        st.caption(
            "“no route” means Google found no transit route at that departure time. "
            "A walking time is never substituted."
        )


def _comparison_panel(enriched) -> None:
    comparison = enriched.comparison
    if comparison is None:
        st.caption("No comparison.")
        return

    if comparison.area_rent_usd is None:
        st.caption(comparison.note or "No comparison available.")
        return

    columns = st.columns(3)
    columns[0].metric(f"This {comparison.bed_bucket}", f"${enriched.listing.details.rent_usd:,}")
    columns[1].metric(
        f"{comparison.westegg_neighborhood} {comparison.statistic}",
        f"${comparison.area_rent_usd:,}",
    )
    columns[2].metric(
        "Difference",
        f"{comparison.diff_pct:+.1f}%",
        delta=f"${comparison.diff_usd:+,}",
        delta_color="inverse",   # cheaper than the area is good news
    )
    st.caption(comparison.note or "")
    if comparison.match_confidence == "low":
        st.warning(
            f"The match from “{enriched.listing.location.neighborhood}” to "
            f"“{comparison.westegg_neighborhood}” is low confidence, so treat this "
            f"comparison with care."
        )


def _errors(errors) -> None:
    if not errors:
        return
    with st.expander(f"{len(errors)} part(s) of this scan were incomplete"):
        for error in errors:
            st.markdown(f"- `{error.part}` — {error.message}")


def render() -> None:
    ui.page("Listings")
    ui.run_banner()
    if ui.empty_state():
        return

    filters = _filters()
    rows = api.list_listings(filters)

    st.caption(f"{len(rows)} listing(s)")
    if not rows:
        st.info("No listings match these filters. Widen them in the sidebar.")
        return

    _table(rows)

    st.divider()
    st.subheader("Details")
    labels = {
        f"{row.address.split(',')[0]}{' #' + row.unit if row.unit else ''} "
        f"— ${row.rent_usd:,}": row.listing_id
        for row in rows
    }
    chosen = st.selectbox("Listing", options=list(labels))
    if chosen:
        detail = api.get_listing(labels[chosen])
        if detail is None:
            st.warning("That listing is no longer in the database.")
        else:
            _detail(detail)
