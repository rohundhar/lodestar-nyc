"""The landing page: what the last run found, and where to go next."""

from __future__ import annotations

import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingFilters

from . import components as ui


def render() -> None:
    ui.page("RentSearch")
    st.caption(
        "Every NYC listing from your email alerts, pre-researched: flood risk, "
        "rent stabilization, housing violations, what's walkable, your commute, "
        "and how the rent compares with the neighbourhood."
    )
    ui.run_banner()
    st.divider()

    if ui.empty_state():
        return

    rows = api.list_listings(ListingFilters(limit=1000))
    flagged = [row for row in rows if any(f.kind == "bad" for f in row.flags)]
    cheap = [row for row in rows if row.diff_pct is not None and row.diff_pct <= -10]

    columns = st.columns(4)
    columns[0].metric("Listings", len(rows))
    columns[1].metric("Below the area median", len(cheap))
    columns[2].metric("With a serious flag", len(flagged))
    columns[3].metric("Destinations", len(api.list_destinations()))

    st.divider()
    left, right = st.columns(2)

    with left:
        st.subheader("Best value")
        st.caption("Furthest below the neighbourhood median for the bedroom count.")
        best = sorted(cheap, key=lambda r: r.diff_pct or 0)[:5]
        if not best:
            st.caption("Nothing is 10% or more below its area median right now.")
        for row in best:
            st.markdown(
                f"**{row.address.split(',')[0]}** — ${row.rent_usd:,} · "
                f"{row.diff_pct:+.1f}% · {row.neighborhood or '—'}"
            )

    with right:
        st.subheader("Worth a closer look")
        st.caption("Listings with a red flag: a flood zone, or an open class C violation.")
        if not flagged:
            st.caption("No listing has a serious flag.")
        for row in flagged[:5]:
            worst = next(f for f in row.flags if f.kind == "bad")
            st.markdown(f"**{row.address.split(',')[0]}** — {worst.text}")

    st.divider()
    st.markdown(
        "Use **Listings** for the full table and the detail per listing, **Map** to see "
        "where they are, **Settings** for your commute destinations, and **Admin** to "
        "run the pipeline or export the data."
    )
