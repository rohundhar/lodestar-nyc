"""Everything known about one listing.

Shared by the map (where a listing becomes selected) and the listings table, so the two
can never drift apart.
"""

from __future__ import annotations

import html

import streamlit as st
from rentsearch.api_models import ListingDetail

from . import components as ui


def _md_text(text: str) -> str:
    """Text that renders literally inside a markdown link label."""
    for char in "\\[]*_`":
        text = text.replace(char, "\\" + char)
    return text


def _other_sites(detail: ListingDetail) -> list[tuple[str, str]]:
    """(site, url) for every other site the apartment was seen on, each once."""
    row = detail.row
    links: list[tuple[str, str]] = []
    for sighting in detail.enriched.listing.sightings:
        url = str(sighting.url) if sighting.url else None
        if not url or url == row.listing_url or any(url == u for _s, u in links):
            continue
        links.append((sighting.source.label, url))
    return links


COVER_HEIGHT_PX = 220


def cover(detail: ListingDetail) -> None:
    """The cover photo from the alert email, cropped to a banner, linking to the listing.

    Not st.image: that shows the whole image, about 370px tall in the side panel. The
    URL goes to the browser as-is either way -- the dashboard never fetches the photo.
    """
    row = detail.row
    if not row.photo_url:
        return
    image = (
        f"<img src='{html.escape(row.photo_url, quote=True)}' alt='' "
        f"referrerpolicy='no-referrer' style='width:100%;height:{COVER_HEIGHT_PX}px;"
        f"object-fit:cover;border-radius:8px;display:block'>"
    )
    if row.listing_url:
        image = (
            f"<a href='{html.escape(row.listing_url, quote=True)}' target='_blank' "
            f"rel='noopener noreferrer'>{image}</a>"
        )
    st.markdown(image, unsafe_allow_html=True)


def header(detail: ListingDetail) -> None:
    """The address -- itself the link to the listing -- and a button nobody can miss.

    Streamlit opens markdown links and link buttons in a new tab, so the dashboard stays
    where it was.
    """
    row = detail.row
    heading = row.address.split(",")[0] + (f" — {row.unit}" if row.unit else "")
    if row.listing_url:
        st.markdown(f"### [{_md_text(heading)} ↗]({row.listing_url})")
        st.link_button(
            f"Open the listing on {row.source_label} ↗", row.listing_url,
            type="primary", width="stretch",
        )
    else:
        st.subheader(heading)
        st.caption("The alert email had no link to this listing.")
    others = _other_sites(detail)
    if others:
        st.caption(
            "Also seen on: " + " · ".join(f"[{_md_text(site)} ↗]({url})" for site, url in others)
        )


def _summary(detail: ListingDetail, per_row: int) -> None:
    """The address and link, the verdict, and the headline numbers."""
    row, enriched = detail.row, detail.enriched
    header(detail)
    if row.verdict:
        st.markdown(f"**{row.verdict}**")

    metrics = [
        ("Rent", f"${row.rent_usd:,}", None),
        ("Beds", "Studio" if row.beds == 0 else f"{row.beds:g}", None),
        (
            "vs. the area",
            ui.diff_label(row),
            enriched.comparison.note if enriched.comparison else None,
        ),
        ("Baths", f"{row.baths:g}" if row.baths else "—", None),
    ]
    for start in range(0, len(metrics), per_row):
        columns = st.columns(per_row)
        for column, (label, value, help_text) in zip(
            columns, metrics[start : start + per_row], strict=True
        ):
            column.metric(label, value, help=help_text)


def render(detail: ListingDetail, compact: bool = False) -> None:
    """The full research for one listing.

    `compact` is for a side panel beside the map: the same content, stacked to fit a
    column about a third of the page wide.
    """
    row, enriched = detail.row, detail.enriched

    if compact:
        # Beside the map, the photo keeps the apartment in view while reading about it.
        cover(detail)
        _summary(detail, per_row=2)
    elif row.photo_url:
        # Full width (the List View): the photo on the left, the headline facts beside it.
        photo, facts = st.columns([2, 3])
        with photo:
            cover(detail)
        with facts:
            _summary(detail, per_row=2)
    else:
        _summary(detail, per_row=4)

    ui.render_flags(row.flags)

    # Pros and cons are hidden for now, not removed: uncomment to bring them back.
    # if enriched.report and (enriched.report.pros or enriched.report.cons):
    #     if compact:
    #         pros = cons = st.container()
    #     else:
    #         pros, cons = st.columns(2)
    #     with pros:
    #         st.markdown("**Pros**")
    #         for item in enriched.report.pros:
    #             st.markdown(f"- {item}")
    #     with cons:
    #         st.markdown("**Cons**")
    #         for item in enriched.report.cons:
    #             st.markdown(f"- {item}")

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
