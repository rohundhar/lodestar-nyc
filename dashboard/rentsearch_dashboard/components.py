"""Shared widgets and formatting for every page.

Everything here reads only `rentsearch.api` and `rentsearch.api_models`. The near/ok/far
thresholds come from `api.ui_config()`, never from config.yaml directly.
"""

from __future__ import annotations

from datetime import datetime

import streamlit as st
from rentsearch import api
from rentsearch.api_models import Flag, FloodStatus, ListingRow, UiConfig

# What each flood status means to a renter, in the words the spec specifies.
FLOOD_TEXT: dict[str, str] = {
    "both_maps": "In zone (both maps)",
    "effective_only": "In zone (2007 map only)",
    "preliminary_only": "In zone (2015 preliminary map only)",
    "neither": "Not in a zone",
}
FLOOD_HELP: dict[str, str] = {
    "both_maps": "Inside a Special Flood Hazard Area on FEMA's 2007 effective map "
                 "(which sets flood-insurance requirements) and on the 2015 "
                 "preliminary map (which NYC's building code follows).",
    "effective_only": "Inside a flood zone on FEMA's 2007 effective map, which is the "
                      "one that sets flood-insurance requirements.",
    "preliminary_only": "Inside a flood zone only on the 2015 preliminary map. NYC's "
                        "building code follows the more restrictive of the two maps.",
    "neither": "Outside the mapped flood zones on both maps.",
}
BADGE = {"near": "🟢", "ok": "🟡", "far": "🔴"}
FLAG_ICON = {"good": "🟢", "warn": "🟠", "bad": "🔴"}


@st.cache_data(ttl=10)
def ui_config() -> UiConfig:
    """Cached briefly: it comes from a file that rarely changes."""
    return api.ui_config()


def page(title: str, icon: str = "🏙️") -> None:
    st.set_page_config(page_title=f"{title} · RentSearch", page_icon=icon, layout="wide")
    st.title(title)


def flood_label(status: FloodStatus | None, distance_m: float | None = None) -> str:
    if status is None:
        return "—"
    text = FLOOD_TEXT.get(status, status)
    if status == "neither" and distance_m is not None:
        return f"{text} ({int(distance_m)} m away)"
    if status == "neither" and distance_m is None:
        # The maps have not been built, so we genuinely do not know.
        return "Unknown"
    return text


def stabilized_label(on_list: bool | None) -> str:
    """The lists name buildings, never apartments, so the wording must not overclaim."""
    if on_list is True:
        return "Building has registered rent-stabilized units"
    if on_list is False:
        return "Not on the list"
    return "Unknown"


def walk_label(minutes: int | None, category: str = "default") -> str:
    if minutes is None:
        return "—"
    badge = ui_config().badge(category, minutes)
    return f"{BADGE.get(badge, '')} {minutes} min".strip()


def minutes_label(minutes: int | None, category: str = "commute") -> str:
    if minutes is None:
        return "no route"
    badge = ui_config().badge(category, minutes)
    return f"{BADGE.get(badge, '')} {minutes} min".strip()


def diff_label(row: ListingRow) -> str:
    if row.diff_pct is None:
        return "—"
    mark = "?" if row.comparison_uncertain else ""
    return f"{row.diff_pct:+.1f}%{mark}"


def flags_label(flags: list[Flag]) -> str:
    return " ".join(FLAG_ICON.get(flag.kind, "") for flag in flags)


def render_flags(flags: list[Flag]) -> None:
    if not flags:
        st.caption("No flags raised.")
        return
    for flag in flags:
        st.markdown(f"{FLAG_ICON.get(flag.kind, '•')} {flag.text}")


def when(value: datetime | None) -> str:
    return "—" if value is None else value.strftime("%a %-d %b, %H:%M")


def run_banner() -> None:
    """The last run's time, counts and any problems. Shown at the top of every page."""
    try:
        run = api.latest_run()
    except Exception as exc:  # noqa: BLE001 - never let the banner break a page
        st.error(f"Could not read the database: {exc}")
        return

    if run is None:
        st.info(
            "No run yet. Use **Run now** on the Admin page, or `./rentsearch run` in a "
            "terminal, to research the listings in your inbox."
        )
        return

    cost = f"${run.claude_cost_usd:.2f}" if run.claude_cost_usd else "—"
    columns = st.columns([3, 2, 2, 2])
    columns[0].caption(f"**Last run** {when(run.started_at)} · `{run.status}`")
    columns[1].caption(f"**Listings** {run.new_listings}")
    columns[2].caption(f"**Scanned** {run.counts.get('scanned', 0)}")
    columns[3].caption(f"**Claude cost** {cost}")

    if run.status == "failed":
        st.error(
            "The last run failed before it could read any mail. The usual cause is a "
            "wrong Gmail app password — run `./rentsearch doctor` to check."
        )
    if run.errors:
        with st.expander(f"{len(run.errors)} thing(s) were incomplete in the last run"):
            for problem in run.errors:
                st.markdown(f"- {problem}")
            st.caption(
                "Flood zones, rent stabilization and the price comparison stay blank "
                "until the public datasets are built (the phase 2 setup jobs)."
            )


def empty_state() -> bool:
    """Show guidance when there are no listings yet. True if the page should stop."""
    options = api.filter_options()
    if options.total_listings:
        return False

    st.info("There are no researched listings yet.")
    st.markdown(
        """
        **To get some:**

        1. Make sure your alert emails are arriving — StreetEasy, Zillow and
           Apartments.com are picked up automatically; other sites need the
           `RentSearch` Gmail label.
        2. Run the pipeline: **Run now** on the Admin page, or `./rentsearch run`.

        To look around the interface without any of that, seed the sample database:

        ```
        ./rentsearch demo-db
        RENTSEARCH_DB=data/demo.db make dashboard
        ```
        """
    )
    return True
