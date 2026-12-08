"""Settings: the commute destinations, up to three.

Each address is geocoded when saved and the save is refused if it cannot be found —
a destination with no coordinates would silently produce no commute times at all.
"""

from __future__ import annotations

import streamlit as st
from rentsearch import api

from . import components as ui


def render() -> None:
    ui.page("Settings")

    flash = st.session_state.pop("flash", None)
    if flash:
        st.success(flash)

    limit = ui.ui_config().max_destinations
    destinations = api.list_destinations()

    st.subheader("Commute destinations")
    st.caption(
        f"Up to {limit}. Every listing gets a door-to-door transit time to each one, "
        f"leaving at 8:30 on the next weekday."
    )

    if destinations:
        for destination in destinations:
            with st.container(border=True):
                columns = st.columns([3, 5, 2])
                columns[0].markdown(f"**{destination.name}**")
                columns[1].caption(destination.address)
                if columns[2].button(
                    "Remove", key=f"remove-{destination.destination_id}",
                    width="stretch",
                ):
                    api.delete_destination(destination.destination_id)
                    # st.rerun() discards anything written before it, so the
                    # confirmation is carried across the rerun instead.
                    st.session_state["flash"] = f"Removed {destination.name}."
                    st.rerun()
    else:
        st.info("No destinations yet. Commute columns stay empty until you add one.")

    if len(destinations) >= limit:
        st.caption(f"That's the limit of {limit}. Remove one to add another.")
    else:
        with st.form("add-destination", clear_on_submit=True):
            st.markdown("**Add a destination**")
            name = st.text_input("Name", placeholder="Work")
            address = st.text_input(
                "Address",
                placeholder="350 Fifth Ave, New York, NY 10118",
                help="A full street address works best. It is looked up when you save.",
            )
            if st.form_submit_button("Save", type="primary"):
                _save(name, address)

    st.divider()
    _display_settings()


def _save(name: str, address: str) -> None:
    if not name.strip() or not address.strip():
        st.warning("Both a name and an address are needed.")
        return
    try:
        saved = api.save_destination(name, address)
    except api.ApiError as exc:
        st.error(str(exc))
        return
    st.success(f"Saved **{saved.name}** — {saved.address}")
    st.info("Commute times appear after the next run.")


def _display_settings() -> None:
    """Read-only: these live in config.yaml, which the dashboard does not write."""
    config = ui.ui_config()
    st.subheader("Display thresholds")
    st.caption(
        "From `config.yaml`: where a walk or commute stops counting as near, then ok. "
        "The List View shades its time cells by these. Edit the file and reload to "
        "change them."
    )
    st.dataframe(
        [
            {
                "What": name,
                "Near, up to": f"{bounds.near_max} min",
                "OK, up to": f"{bounds.ok_max} min",
                "Far": f"over {bounds.ok_max} min",
            }
            for name, bounds in config.badges.items()
        ],
        width="stretch", hide_index=True,
    )
    st.caption(
        f"Violations are reported for the last {config.violations_window_years} years. "
        f"A listing counts as near a flood zone within {config.near_flood_m} m. "
        f"Up to {config.places_per_category} places are kept per category."
    )
