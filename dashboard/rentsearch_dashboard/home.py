"""Home: where the dashboard opens.

Top to bottom: the way into every other page (Explore and Customize), the best and
worst value side by side, and what the tool did on its last run.
"""

from __future__ import annotations

import html

import streamlit as st
from rentsearch import api
from rentsearch.api_models import ListingFilters, ListingRow

from . import components as ui
from . import navigation as nav

CARDS = 4
PER_ROW = 2  # Best and Worst share a row, so each gets half the width: two cards across
# The same cut-offs as the map's colour bands, so a listing called good value here is
# green there.
BEST_MAX_PCT = -10.0
WORST_MIN_PCT = 15.0


def _photo(row: ListingRow) -> str:
    """The cover photo from the alert email, linking to the listing; a quiet box if none.

    The URL goes to the browser as-is: the dashboard never fetches the photo.
    """
    if not row.photo_url:
        return '<div class="rs-nophoto">No photo in the alert</div>'
    image = (
        f"<img class='rs-photo' src='{html.escape(row.photo_url, quote=True)}' alt='' "
        f"referrerpolicy='no-referrer'>"
    )
    if row.listing_url:
        image = (
            f"<a href='{html.escape(row.listing_url, quote=True)}' target='_blank' "
            f"rel='noopener noreferrer'>{image}</a>"
        )
    return image


def _card(row: ListingRow) -> None:
    street = row.address.split(",")[0]
    beds = "Studio" if row.beds == 0 else f"{row.beds:g} bed"
    with st.container(border=True):
        st.markdown(_photo(row), unsafe_allow_html=True)
        title = f"**[{street}]({row.listing_url})**" if row.listing_url else f"**{street}**"
        st.markdown(title)
        st.markdown(f"${row.rent_usd:,} · {beds} · {ui.diff_label(row)}")
        st.caption(row.neighborhood or "—")


def _value_block(title: str, blurb: str, rows: list[ListingRow], none_text: str) -> None:
    st.subheader(title)
    st.caption(blurb)
    if not rows:
        st.caption(none_text)
        return
    for start in range(0, len(rows), PER_ROW):
        for column, row in zip(st.columns(PER_ROW), rows[start:start + PER_ROW]):
            with column:
                _card(row)


def _start_here() -> None:
    """The way into the rest of the dashboard: look at the listings, or set things up."""
    explore, customize = st.columns(2, gap="large")
    with explore:
        st.subheader("Explore")
        st.caption("The same listings, two ways to look at them.")
        for column, key in zip(st.columns(2), ("map", "list")):
            with column:
                nav.tile(key, "explore")
    with customize, st.container(key="rs-customize-group"):
        st.subheader("Customize")
        st.caption("Set the search up and keep it running.")
        for column, key in zip(st.columns(2), ("settings", "admin")):
            with column:
                nav.tile(key, "customize")


def _tool_update() -> None:
    """What the pipeline did on its last run."""
    st.subheader("Tool Update")
    try:
        run = api.latest_run()
    except Exception as exc:  # noqa: BLE001 - never let this break the page
        st.error(f"Could not read the database: {exc}")
        return
    if run is None:
        st.info(
            "No run yet. Use **Run now** on the Admin page, or `./rentsearch run` in a "
            "terminal, to research the listings in your inbox."
        )
        return

    columns = st.columns(4)
    columns[0].metric("Last run", ui.when(run.started_at), help=f"Status: {run.status}")
    columns[1].metric(
        "Listings gathered", run.new_listings,
        help="Distinct apartments in this run's alert emails, after merging duplicates.",
    )
    columns[2].metric(
        "Scanned", run.counts.get("scanned", 0),
        help="Listings researched this run: new ones, ones whose research had expired, "
        "and any left over from an earlier run.",
    )
    columns[3].metric(
        "Claude cost",
        f"${run.claude_cost_usd:.2f}" if run.claude_cost_usd else "—",
    )

    if run.status == "failed":
        st.error(
            "The last run failed before it could read any mail. The usual cause is a "
            "wrong Gmail app password — run `./rentsearch doctor` to check."
        )
    if run.errors:
        with st.expander(f"{len(run.errors)} thing(s) were incomplete in the last run"):
            for problem in run.errors:
                st.markdown(f"- {problem}")


def render() -> None:
    ui.page("Home", home=True)
    st.caption(
        "Every NYC listing from your email alerts, pre-researched: flood risk, "
        "rent stabilization, housing violations, what's walkable, your commute, "
        "and how the rent compares with the neighbourhood."
    )

    _start_here()
    st.divider()

    # With nothing researched yet there is no value to show; the rest still applies.
    if not ui.empty_state():
        rows = api.list_listings(ListingFilters(limit=1000))
        compared = [row for row in rows if row.diff_pct is not None]
        best = sorted((r for r in compared if r.diff_pct <= BEST_MAX_PCT),
                      key=lambda r: r.diff_pct)
        worst = sorted((r for r in compared if r.diff_pct >= WORST_MIN_PCT),
                       key=lambda r: r.diff_pct, reverse=True)

        best_column, worst_column = st.columns(2, gap="large")
        with best_column:
            _value_block(
                "Best value",
                f"Furthest below the neighbourhood median for the bedroom count "
                f"({abs(BEST_MAX_PCT):g}% or more).",
                best[:CARDS],
                f"Nothing is {abs(BEST_MAX_PCT):g}% or more below its area median right now.",
            )
        with worst_column:
            _value_block(
                "Worst value",
                f"Furthest above the neighbourhood median ({WORST_MIN_PCT:g}% or more).",
                worst[:CARDS],
                f"Nothing is {WORST_MIN_PCT:g}% or more above its area median right now.",
            )

    st.divider()
    _tool_update()
