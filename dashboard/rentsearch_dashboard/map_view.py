"""The map: every listing as a dot, coloured by how its rent compares with the area."""

from __future__ import annotations

import pydeck
import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingFilters, ListingRow

from . import components as ui

# Colour by price against the neighbourhood, which is the thing a map can show that a
# table cannot: where the cheap-for-the-area listings cluster.
COLOURS = {
    "below": [16, 133, 101],     # green: 10%+ under the area
    "near": [84, 110, 140],      # slate: about the area
    "above": [191, 78, 60],      # red: 15%+ over
    "unknown": [140, 140, 148],  # grey: no comparison (studios, or no rent map yet)
}
LEGEND = {
    "below": "10%+ below the area",
    "near": "About the area",
    "above": "15%+ above the area",
    "unknown": "No comparison",
}
FLOOD_IN_ZONE = ("both_maps", "effective_only", "preliminary_only")


def _band(row: ListingRow) -> str:
    if row.diff_pct is None:
        return "unknown"
    if row.diff_pct <= -10:
        return "below"
    if row.diff_pct >= 15:
        return "above"
    return "near"


def _points(rows: list[ListingRow]) -> list[dict]:
    points = []
    for row in rows:
        band = _band(row)
        points.append({
            "lat": row.lat,
            "lng": row.lng,
            "colour": COLOURS[band],
            # Scale the dot with the rent so the map reads at a glance.
            "radius": 40 + min(row.rent_usd, 8000) / 110,
            "address": row.address.split(",")[0] + (f" #{row.unit}" if row.unit else ""),
            "rent": f"${row.rent_usd:,}",
            "beds": "Studio" if row.beds == 0 else f"{row.beds:g} bed",
            "neighborhood": row.neighborhood or "—",
            "vs_area": ui.diff_label(row),
            "flood": ui.flood_label(row.flood_status, row.flood_distance_m),
            "subway": (
                f"{row.nearest_subway} · {row.subway_walk_min} min"
                if row.nearest_subway and row.subway_walk_min is not None else "—"
            ),
        })
    return points


def render() -> None:
    ui.page("Map", icon="🗺️")
    ui.run_banner()
    if ui.empty_state():
        return

    with st.sidebar:
        st.header("Map")
        hide_flood = st.checkbox("Hide flood zones")
        in_zone_only = st.checkbox("Only flood zones", help="To see what you'd be ruling out.")

    rows = api.list_listings(ListingFilters(hide_flood_zone=hide_flood))
    if in_zone_only:
        rows = [row for row in rows if row.flood_status in FLOOD_IN_ZONE]

    if not rows:
        st.info("No listings to map with these options.")
        return

    points = _points(rows)
    layer = pydeck.Layer(
        "ScatterplotLayer",
        data=points,
        get_position=["lng", "lat"],
        get_fill_color="colour",
        get_radius="radius",
        radius_min_pixels=5,
        radius_max_pixels=28,
        pickable=True,
        opacity=0.82,
        stroked=True,
        get_line_color=[255, 255, 255],
        line_width_min_pixels=1,
    )
    view = pydeck.ViewState(
        latitude=sum(p["lat"] for p in points) / len(points),
        longitude=sum(p["lng"] for p in points) / len(points),
        zoom=11 if len(points) > 1 else 14,
        pitch=0,
    )
    st.pydeck_chart(
        pydeck.Deck(
            layers=[layer],
            initial_view_state=view,
            map_style=None,  # follows the Streamlit theme, so it works in light and dark
            tooltip={
                "html": (
                    "<b>{address}</b><br/>{rent} · {beds}<br/>"
                    "{neighborhood} · {vs_area} vs. area<br/>"
                    "Flood: {flood}<br/>Subway: {subway}"
                ),
                "style": {"backgroundColor": "#1f2430", "color": "white",
                          "fontSize": "12px", "padding": "8px"},
            },
        ),
        width="stretch",
    )

    bands = [_band(row) for row in rows]
    columns = st.columns(len(LEGEND))
    for column, (band, label) in zip(columns, LEGEND.items(), strict=True):
        red, green, blue = COLOURS[band]
        column.markdown(
            f"<span style='display:inline-block;width:11px;height:11px;border-radius:50%;"
            f"background:rgb({red},{green},{blue});margin-right:6px'></span>"
            f"{label} ({bands.count(band)})",
            unsafe_allow_html=True,
        )
    st.caption("Dot size follows the rent. Hover a dot for the details.")
