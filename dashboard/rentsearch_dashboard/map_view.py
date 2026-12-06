"""The map: the primary way to look at what the pipeline found.

How it works:
  * every apartment is a dot, coloured by how its rent compares with its neighbourhood;
  * hovering a dot shows the headline facts;
  * clicking one SELECTS it -- the map then draws everything within walking distance as
    its own pin (groceries, subway, coffee, delis, parks, libraries) plus each saved
    destination, and the full research for that apartment opens underneath.

Identity of the pins is carried by a glyph, not by colour; see components.CATEGORY_GLYPH
for why that is not a stylistic choice.
"""

from __future__ import annotations

import html

import pydeck
import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingFilters, ListingRow

from . import components as ui
from . import detail as detail_view

SELECTED_KEY = "selected_listing"
MAP_KEY = "apartment_map"
LISTING_LAYER = "apartments"

# Rent against the neighbourhood: the one thing a map can show that a table cannot --
# where the good-value listings cluster. Three bands, which is also the most colour can
# carry on a map (see components).
BANDS = {
    "below": ((0, 138, 23), "10%+ below the area"),
    "near": ((84, 110, 140), "About the area"),
    "above": ((236, 70, 71), "15%+ above the area"),
    "unknown": ((140, 140, 148), "No comparison"),
}
FLOOD_IN_ZONE = ("both_maps", "effective_only", "preliminary_only")

# Every layer shares ONE tooltip template, and Streamlit leaves a `{field}` the hovered
# object lacks in place as literal text. So every point -- apartment or pin -- carries
# exactly these keys, already worded for its own kind; unused lines are "" and collapse.
TOOLTIP_KEYS = ("tip_title", "tip_sub", "tip_1", "tip_2", "tip_3", "tip_4")


def _tooltip(title: str, sub: str = "", *lines: str) -> dict[str, str]:
    """The tooltip fields for one point. Values land in innerHTML, so they are escaped."""
    values = [title, sub, *lines][: len(TOOLTIP_KEYS)]
    values += [""] * (len(TOOLTIP_KEYS) - len(values))
    return {key: html.escape(value) for key, value in zip(TOOLTIP_KEYS, values, strict=True)}


def _band(row: ListingRow) -> str:
    if row.diff_pct is None:
        return "unknown"
    if row.diff_pct <= -10:
        return "below"
    if row.diff_pct >= 15:
        return "above"
    return "near"


# ---------- the sidebar ----------


def _filters() -> ListingFilters:
    options = api.filter_options()
    destinations = api.list_destinations()

    with st.sidebar:
        st.header("Filters")
        beds = st.multiselect(
            "Bedrooms", options=options.beds,
            format_func=lambda b: "Studio" if b == 0 else f"{b:g} bed",
        )
        rent_min, rent_max = options.rent_min or 0, options.rent_max or 10_000
        rent = (
            st.slider("Rent", min_value=rent_min, max_value=rent_max,
                      value=(rent_min, rent_max), step=50, format="$%d")
            if rent_max > rent_min else (rent_min, rent_max)
        )
        neighborhoods = st.multiselect("Neighborhood", options=options.neighborhoods)
        max_subway = st.slider("Max walk to the subway (min)", 0, 40, 40)
        max_commute = st.slider("Max commute (min)", 0, 120, 120) if destinations else 120
        hide_flood = st.checkbox("Hide flood zones")
        stabilized_only = st.checkbox("Rent-stabilized buildings only")

    return ListingFilters(
        beds=beds or None,
        rent_min=rent[0] if rent[0] != rent_min else None,
        rent_max=rent[1] if rent[1] != rent_max else None,
        max_subway_min=max_subway if max_subway < 40 else None,
        max_commute_min=max_commute if max_commute < 120 else None,
        hide_flood_zone=hide_flood,
        stabilized_only=stabilized_only,
        neighborhoods=neighborhoods or None,
        limit=1000,
    )


# ---------- the layers ----------


def _apartment_points(rows: list[ListingRow], selected: str | None) -> list[dict]:
    points = []
    for row in rows:
        is_selected = row.listing_id == selected
        colour, _label = BANDS[_band(row)]
        points.append({
            "listing_id": row.listing_id,
            "lat": row.lat,
            "lng": row.lng,
            # Dim the others once one is chosen, so the selection is obvious.
            "colour": [*colour, 235 if is_selected or selected is None else 70],
            "radius": 150 if is_selected else 60,
            "line_colour": [255, 255, 255, 255] if is_selected else [255, 255, 255, 120],
            **_tooltip(
                row.address.split(",")[0] + (f" #{row.unit}" if row.unit else ""),
                f"${row.rent_usd:,} · " + ("Studio" if row.beds == 0 else f"{row.beds:g} bed"),
                row.neighborhood or "—",
                f"{ui.diff_label(row)} vs. area",
                f"Flood: {ui.flood_label(row.flood_status, row.flood_distance_m)}",
                "Subway: " + (
                    f"{row.nearest_subway} · {row.subway_walk_min} min"
                    if row.nearest_subway and row.subway_walk_min is not None else "—"
                ),
            ),
        })
    return points


# The legend's plural "Your destinations" reads wrong on a single pin.
PIN_KIND_LABEL = {"destination": "Your destination"}


def _pin_points(listing_map) -> list[dict]:
    points = []
    for pin in listing_map.pins:
        if pin.kind == "listing":
            continue
        colour = ui.CATEGORY_RGB.get(pin.kind, (128, 128, 128))
        points.append({
            "lat": pin.lat,
            "lng": pin.lng,
            "colour": [*colour, 230],
            "glyph": ui.CATEGORY_GLYPH.get(pin.kind, "•"),
            **_tooltip(
                pin.name,
                PIN_KIND_LABEL.get(pin.kind) or ui.CATEGORY_LABEL.get(pin.kind, pin.kind),
                f"{'/'.join(pin.lines)} trains" if pin.lines else "",
                pin.detail,
            ),
            # A destination is a place in its own right, not a corner shop.
            "radius": 110 if pin.kind == "destination" else 55,
        })
    return points


def _deck(
    apartments: list[dict], pins: list[dict], centre: tuple[float, float], zoom: float
) -> pydeck.Deck:
    layers = [
        pydeck.Layer(
            "ScatterplotLayer",
            id=LISTING_LAYER,
            data=apartments,
            get_position=["lng", "lat"],
            get_fill_color="colour",
            get_radius="radius",
            radius_min_pixels=6,
            radius_max_pixels=26,
            pickable=True,
            auto_highlight=True,
            stroked=True,
            get_line_color="line_colour",
            line_width_min_pixels=1,
        )
    ]

    if pins:
        layers.append(
            pydeck.Layer(
                "ScatterplotLayer",
                id="place_pins",
                data=pins,
                get_position=["lng", "lat"],
                get_fill_color="colour",
                get_radius="radius",
                radius_min_pixels=11,
                radius_max_pixels=22,
                pickable=True,
                stroked=True,
                get_line_color=[255, 255, 255, 230],
                line_width_min_pixels=2,
            )
        )
        # The glyph is the identity channel, so it goes on top of its own dot.
        layers.append(
            pydeck.Layer(
                "TextLayer",
                id="place_glyphs",
                data=pins,
                get_position=["lng", "lat"],
                get_text="glyph",
                get_size=15,
                get_color=[255, 255, 255, 255],
                get_alignment_baseline="'center'",
                pickable=False,
            )
        )

    return pydeck.Deck(
        layers=layers,
        initial_view_state=pydeck.ViewState(
            latitude=centre[0], longitude=centre[1], zoom=zoom, pitch=0
        ),
        map_style=None,  # follows the Streamlit theme, so it works light and dark
        tooltip={
            "html": (
                "<b>{tip_title}</b>"
                "<div style='opacity:.75'>{tip_sub}</div>"
                "<div>{tip_1}</div>"
                "<div>{tip_2}</div>"
                "<div>{tip_3}</div>"
                "<div>{tip_4}</div>"
            ),
            "style": {
                "backgroundColor": "#1f2430", "color": "white",
                "fontSize": "12px", "padding": "8px", "borderRadius": "6px",
                "maxWidth": "260px",
            },
        },
    )


# ---------- the page ----------


def _selected_from(event) -> str | None:
    """The listing a click picked, if any."""
    try:
        objects = (event.selection or {}).get("objects", {})
    except AttributeError:
        return None
    picked = objects.get(LISTING_LAYER) or []
    if not picked:
        return None
    return picked[0].get("listing_id")


def render() -> None:
    ui.page("RentSearch", icon="🗺️")
    ui.run_banner()
    if ui.empty_state():
        return

    filters = _filters()
    rows = api.list_listings(filters)

    selected = st.session_state.get(SELECTED_KEY)
    if selected and selected not in {row.listing_id for row in rows}:
        # The filters no longer include what was selected.
        selected = None
        st.session_state[SELECTED_KEY] = None

    headline = st.columns(4)
    headline[0].metric("Listings", len(rows))
    headline[1].metric(
        "Below the area", sum(1 for r in rows if r.diff_pct is not None and r.diff_pct <= -10)
    )
    headline[2].metric(
        "With a red flag", sum(1 for r in rows if any(f.kind == "bad" for f in r.flags))
    )
    headline[3].metric("Destinations", len(api.list_destinations()))

    if not rows:
        st.info("No listings match these filters. Widen them in the sidebar.")
        return

    listing_map = api.listing_map(selected) if selected else None
    pins = _pin_points(listing_map) if listing_map else []

    if listing_map:
        centre = (listing_map.center_lat, listing_map.center_lng)
        zoom = 14.2
    else:
        centre = (
            sum(r.lat for r in rows) / len(rows),
            sum(r.lng for r in rows) / len(rows),
        )
        zoom = 11.0 if len(rows) > 1 else 14.0

    event = st.pydeck_chart(
        _deck(_apartment_points(rows, selected), pins, centre, zoom),
        width="stretch",
        height=560,
        key=MAP_KEY,
        on_select="rerun",
        selection_mode="single-object",
    )

    clicked = _selected_from(event)
    if clicked and clicked != selected:
        st.session_state[SELECTED_KEY] = clicked
        st.rerun()

    if listing_map:
        counts: dict[str, int] = {}
        for pin in listing_map.pins:
            if pin.kind != "listing":
                counts[pin.kind] = counts.get(pin.kind, 0) + 1
        st.caption("Around the selected apartment:")
        ui.category_legend(ui.PIN_ORDER, counts)
        if st.button("Clear selection"):
            st.session_state[SELECTED_KEY] = None
            st.rerun()
    else:
        st.caption("**Click an apartment** to see what is around it. Colour is its rent "
                   "against the neighbourhood median:")
        columns = st.columns(len(BANDS))
        bands = [_band(row) for row in rows]
        for column, (band, (colour, label)) in zip(columns, BANDS.items(), strict=True):
            red, green, blue = colour
            column.markdown(
                f"<span style='display:inline-block;width:11px;height:11px;"
                f"border-radius:50%;background:rgb({red},{green},{blue});"
                f"margin-right:6px;vertical-align:middle'></span>"
                f"{label} ({bands.count(band)})",
                unsafe_allow_html=True,
            )

    st.divider()
    if selected:
        found = api.get_listing(selected)
        if found is None:
            st.warning("That listing is no longer in the database.")
        else:
            detail_view.render(found)
    else:
        st.info(
            "Nothing selected. Click a dot on the map, or use the **Listings** page for "
            "the full table."
        )
