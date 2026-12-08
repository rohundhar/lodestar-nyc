"""The listings table: filters, the table itself, and a detail view per listing."""

from __future__ import annotations

import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingDetail, ListingFilters, ListingRow

from . import brand
from . import components as ui
from . import detail as detail_view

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


FLAG_ORDER = {"bad": 0, "warn": 1, "good": 2}


ADDRESS_MARK = "#rs-address="


def _address_link(row: ListingRow) -> str:
    """The posting's URL with the address riding in its fragment, for the Address column.

    A link column shows either its URL or text pulled out of the URL by a regex -- it
    cannot take its label from another column. So the address goes after the URL's `#`,
    which the browser never sends to the listing site, and the column displays just that.
    A URL that already has a fragment keeps it, and shows as the URL. With no URL at all,
    the link points back at this page, harmlessly.
    """
    address = row.address.split(",")[0] + (f" #{row.unit}" if row.unit else "")
    url = row.listing_url or ""
    if "#" in url:
        return url
    return f"{url}{ADDRESS_MARK}{address}"


def _minutes(minutes: int | None, missing: str = "—") -> str:
    return missing if minutes is None else f"{minutes} min"


def _flag_text(row: ListingRow) -> str:
    """Every flag in words, the serious ones first."""
    flags = sorted(row.flags, key=lambda f: FLAG_ORDER.get(f.kind, 3))
    return " · ".join(flag.text for flag in flags) or "—"


def _heat_legend(theme: str) -> None:
    swatches = "".join(
        f"<span style='display:inline-flex;align-items:center;gap:.35rem;margin-right:1rem'>"
        f"<span style='width:.9rem;height:.9rem;border-radius:3px;background:{fill};"
        f"display:inline-block'></span>{label}</span>"
        for badge, label in (("near", "Near"), ("ok", "OK"), ("far", "Far"))
        for fill, _ in [brand.HEAT[theme][badge]]
    )
    st.markdown(
        f"<div style='font-size:.85rem;margin:.25rem 0 .5rem'>{swatches}"
        f"<span style='opacity:.7'>Walk, grocery and commute times. The cut-offs are on "
        f"the Settings page.</span></div>",
        unsafe_allow_html=True,
    )


def _table(rows: list[ListingRow]) -> None:
    """The listings as a table. Time cells are shaded near/ok/far like a heatmap."""
    import pandas as pd  # comes with streamlit; imported here as only this page needs it

    config = ui.ui_config()
    destinations = api.list_destinations()

    records: list[dict[str, str]] = []
    badges: list[dict[str, str | None]] = []   # the same cells' near/ok/far, or None
    for row in rows:
        record = {
            "Address": _address_link(row),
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
            "Walk": _minutes(row.subway_walk_min),
            "Grocery": _minutes(row.grocery_walk_min),
        }
        badge = {
            "Walk": config.badge("default", row.subway_walk_min),
            "Grocery": config.badge("grocery", row.grocery_walk_min),
        }
        for destination in destinations:
            minutes = row.commute_min.get(destination.destination_id)
            mode = row.commute_mode.get(destination.destination_id)
            label = _minutes(minutes, missing="no route")
            if minutes is not None and mode == "drive":
                label += " 🚗"
            record[destination.name] = label
            badge[destination.name] = config.badge("commute", minutes)
        record["Flag"] = _flag_text(row)
        record["Source"] = ", ".join(row.source_labels)
        record["Seen"] = ui.when(row.first_seen)
        records.append(record)
        badges.append(badge)

    theme = brand.current_theme()
    heat = brand.HEAT[theme]
    frame = pd.DataFrame(records)
    badge_frame = pd.DataFrame(badges, index=frame.index)

    def shade(column: pd.Series) -> list[str]:
        if column.name not in badge_frame:
            return [""] * len(column)
        return [
            f"background-color:{heat[b][0]};color:{heat[b][1]}" if b in heat else ""
            for b in badge_frame[column.name]
        ]

    _heat_legend(theme)
    st.dataframe(
        frame.style.apply(shade), width="stretch", hide_index=True,
        column_config={
            "Address": st.column_config.LinkColumn(
                "Address", display_text=ADDRESS_MARK + "(.*)$",
                help="Opens the posting on the listing site.",
            ),
            "Flag": st.column_config.TextColumn("Flag", width="large"),
        },
    )


def render() -> None:
    ui.page("List View", sidebar=True)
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
            detail_view.render(detail)
