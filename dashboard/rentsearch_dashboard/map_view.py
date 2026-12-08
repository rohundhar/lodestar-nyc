"""The map: the primary way to look at what the pipeline found.

How it works:
  * every apartment is a dot, coloured by how its rent compares with its neighbourhood;
  * hovering a dot shows the headline facts;
  * clicking one SELECTS it -- the map then draws everything within walking distance as
    its own pin (groceries, subway, coffee, delis, parks, libraries) plus each saved
    destination, and the full research for that apartment opens underneath.

Around a selected apartment, each place is drawn as its emoji (components.CATEGORY_GLYPH)
on a small white chip, as a picture -- the emoji alone says what it is, so there are no category
colours to learn. The selected apartment itself is a dot in the logo's blue, the colour
of its address link in the panel beside the map.
"""

from __future__ import annotations

from functools import cache
from urllib.parse import quote

import pydeck
import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingFilters, ListingRow

from . import brand
from . import components as ui
from . import detail as detail_view

SELECTED_KEY = "selected_listing"
MAP_KEY = "apartment_map"
# The map widget remembers its last click, and hands it back on every rerun. Clearing the
# selection alone would let that stale click re-select the same apartment at once, so a
# clear also bumps this generation: a new key is a fresh widget with no click remembered,
# which also starts again from the zoomed-out view.
MAP_GENERATION_KEY = "apartment_map_generation"
LISTING_LAYER = "apartments"
OVERVIEW_HEIGHT_PX = 560
SIDE_BY_SIDE_HEIGHT_PX = 640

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

SELECTED_RGB = tuple(int(brand.BLUE[i:i + 2], 16) for i in (1, 3, 5))  # the logo's blue

# Each place is drawn as a picture -- its emoji on a white chip -- with an IconLayer. Not
# with a TextLayer: that uses each character only as a stencil and fills it with one
# flat colour, so a colour emoji comes out as a solid blob. A picture keeps its colours.
ICON_PX = 96
EMOJI_FONTS = "'Apple Color Emoji','Segoe UI Emoji','Noto Color Emoji',sans-serif"


@cache
def _emoji_icon(glyph: str) -> dict:
    """The IconLayer definition for one emoji: an SVG data URL, drawn by the browser."""
    half = ICON_PX // 2
    svg = (
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{ICON_PX}' height='{ICON_PX}'>"
        f"<circle cx='{half}' cy='{half}' r='{half - 3}' fill='white' "
        f"stroke='rgba(22,22,22,0.28)' stroke-width='3'/>"
        f"<text x='{half}' y='{half}' font-size='{int(ICON_PX * 0.62)}' "
        f"font-family=\"{EMOJI_FONTS}\" text-anchor='middle' dominant-baseline='central'>"
        f"{glyph}</text></svg>"
    )
    return {
        "url": "data:image/svg+xml;charset=utf-8," + quote(svg),
        "width": ICON_PX, "height": ICON_PX, "anchorY": half,
    }

# Every layer shares ONE tooltip template, and Streamlit leaves a `{field}` the hovered
# object lacks in place as literal text. So every point -- apartment or pin -- carries
# exactly these keys, already worded for its own kind; unused lines are "" and collapse.
#
# Streamlit HTML-escapes each value as it fills the template, so values are plain text
# (escaping them here too would show "&amp;"), and markup can only come from the template.
# That is why the photo is an <img> in the template, switched on and off by a value.
TOOLTIP_KEYS = ("tip_title", "tip_sub", "tip_1", "tip_2", "tip_3", "tip_4")
PHOTO_KEYS = ("tip_photo", "tip_photo_box", "tip_img")
TOOLTIP_WIDTH_PX = 280
PHOTO_HEIGHT_PX = 150


def _tooltip(
    title: str, sub: str = "", *lines: str, photo_slot: bool = False, photo: str | None = None
) -> dict[str, str]:
    """The tooltip fields for one point.

    `photo_slot` gives the point the photo area at the top (apartments have one, and
    show "No photo" when the alert had none, so every apartment tooltip has one shape).
    """
    values = [title, sub, *lines][: len(TOOLTIP_KEYS)]
    values += [""] * (len(TOOLTIP_KEYS) - len(values))
    fields = dict(zip(TOOLTIP_KEYS, values, strict=True))
    fields["tip_photo"] = photo or ""
    fields["tip_photo_box"] = "block" if photo_slot else "none"
    fields["tip_img"] = "block" if photo_slot and photo else "none"
    return fields


TOOLTIP_HTML = (
    # The photo: the top half. The "No photo" text sits underneath the image, so it also
    # shows when an image link from an old alert has stopped working (onerror hides it).
    f"<div style='display:{{tip_photo_box}};position:relative;height:{PHOTO_HEIGHT_PX}px;"
    "background:#2a3040'>"
    "<div style='position:absolute;top:0;left:0;right:0;bottom:0;display:flex;"
    "align-items:center;justify-content:center;color:#8a93a6;font-size:11px'>No photo</div>"
    "<img src='{tip_photo}' alt='' referrerpolicy='no-referrer' "
    "onerror=\"this.style.display='none'\" "
    "style='display:{tip_img};position:absolute;top:0;left:0;width:100%;height:100%;"
    "object-fit:cover'>"
    "</div>"
    # The facts: the bottom half.
    "<div style='padding:8px 10px 9px'>"
    "<b>{tip_title}</b>"
    "<div style='opacity:.75'>{tip_sub}</div>"
    "<div>{tip_1}</div>"
    "<div>{tip_2}</div>"
    "<div>{tip_3}</div>"
    "<div>{tip_4}</div>"
    "</div>"
)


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
        colour = SELECTED_RGB if is_selected else BANDS[_band(row)][0]
        points.append({
            "listing_id": row.listing_id,
            "lat": row.lat,
            "lng": row.lng,
            # Dim the others once one is chosen, so the selection is obvious.
            "colour": [*colour, 255 if is_selected else 235 if selected is None else 70],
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
                photo_slot=True,
                photo=row.photo_url,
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
        points.append({
            "lat": pin.lat,
            "lng": pin.lng,
            "glyph": ui.CATEGORY_GLYPH.get(pin.kind, "📍"),
            "icon": _emoji_icon(ui.CATEGORY_GLYPH.get(pin.kind, "📍")),
            **_tooltip(
                pin.name,
                PIN_KIND_LABEL.get(pin.kind) or ui.CATEGORY_LABEL.get(pin.kind, pin.kind),
                f"{'/'.join(pin.lines)} trains" if pin.lines else "",
                pin.detail,
            ),
            # A destination is a place in its own right, not a corner shop.
            "size": 46 if pin.kind == "destination" else 38,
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
                "IconLayer",
                id="place_pins",
                data=pins,
                get_position=["lng", "lat"],
                get_icon="icon",
                get_size="size",  # pixels, deck.gl's default unit for icons
                pickable=True,
            )
        )

    return pydeck.Deck(
        layers=layers,
        initial_view_state=pydeck.ViewState(
            latitude=centre[0], longitude=centre[1], zoom=zoom, pitch=0
        ),
        map_style=None,  # follows the Streamlit theme, so it works light and dark
        tooltip={
            "html": TOOLTIP_HTML,
            "style": {
                "backgroundColor": "#1f2430", "color": "white",
                "fontSize": "12px", "padding": "0", "borderRadius": "8px",
                "overflow": "hidden", "width": f"{TOOLTIP_WIDTH_PX}px",
                "boxShadow": "0 4px 14px rgba(0,0,0,.35)",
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


def _clear_selection() -> None:
    """Drop the selection, and the map's memory of the click that made it."""
    st.session_state[SELECTED_KEY] = None
    st.session_state[MAP_GENERATION_KEY] = st.session_state.get(MAP_GENERATION_KEY, 0) + 1


def _map_key() -> str:
    return f"{MAP_KEY}-{st.session_state.get(MAP_GENERATION_KEY, 0)}"


def render() -> None:
    ui.page("Map View", sidebar=True)
    if ui.empty_state():
        return

    filters = _filters()
    rows = api.list_listings(filters)

    selected = st.session_state.get(SELECTED_KEY)
    if selected and selected not in {row.listing_id for row in rows}:
        # The filters no longer include what was selected.
        selected = None
        _clear_selection()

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

    if not selected:
        _overview(rows, centre, zoom)
        return

    # A selection puts the research BESIDE the map, so the two can be read together:
    # the map and its legend on the left, the full detail in a panel of the same height
    # on the right that scrolls by itself.
    map_column, detail_column = st.columns([3, 2], gap="medium")
    with map_column:
        _map(rows, selected, pins, centre, zoom, height=SIDE_BY_SIDE_HEIGHT_PX)
        counts: dict[str, int] = {}
        for pin in listing_map.pins if listing_map else []:
            if pin.kind != "listing":
                counts[pin.kind] = counts.get(pin.kind, 0) + 1
        st.caption("Around the selected apartment:")
        _pin_legend(counts)
        if st.button("Clear selection"):
            _clear_selection()
            st.rerun()
    with detail_column:
        with st.container(height=SIDE_BY_SIDE_HEIGHT_PX + 120, border=False):
            found = api.get_listing(selected)
            if found is None:
                st.warning("That listing is no longer in the database.")
            else:
                detail_view.render(found, compact=True)


def _map(rows, selected, pins, centre, zoom, height: int) -> None:
    """Draw the map, and turn a click on an apartment into the selection."""
    event = st.pydeck_chart(
        _deck(_apartment_points(rows, selected), pins, centre, zoom),
        width="stretch",
        height=height,
        key=_map_key(),
        on_select="rerun",
        selection_mode="single-object",
    )
    clicked = _selected_from(event)
    if clicked and clicked != selected:
        st.session_state[SELECTED_KEY] = clicked
        st.rerun()


def _pin_legend(counts: dict[str, int]) -> None:
    """The selected apartment's blue dot, then each kind of place by its emoji."""
    red, green, blue = SELECTED_RGB
    entries = [
        f"<span style='display:inline-block;margin:0 16px 4px 0;white-space:nowrap'>"
        f"<span style='display:inline-block;width:12px;height:12px;border-radius:50%;"
        f"background:rgb({red},{green},{blue});border:2px solid #fff;"
        f"box-shadow:0 0 0 1px rgba(22,22,22,.25);margin-right:6px;"
        f"vertical-align:middle'></span>This apartment</span>"
    ]
    for kind in ui.PIN_ORDER:
        if counts.get(kind):
            label = ui.CATEGORY_LABEL.get(kind, kind)
            entries.append(
                f"<span style='display:inline-block;margin:0 16px 4px 0;white-space:nowrap'>"
                f"<span style='font-size:1.15rem;margin-right:4px;vertical-align:middle'>"
                f"{ui.CATEGORY_GLYPH.get(kind, '')}</span>{label} ({counts[kind]})</span>"
            )
    st.markdown("".join(entries), unsafe_allow_html=True)


def _overview(rows, centre, zoom) -> None:
    """Nothing selected: the whole map, full width, with the rent-band legend."""
    _map(rows, None, [], centre, zoom, height=OVERVIEW_HEIGHT_PX)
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
    st.info(
        "Nothing selected. Click a dot on the map, or use the **List View** for "
        "the full table."
    )
