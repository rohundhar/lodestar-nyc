"""The page list, and the router that app.py runs.

Home is the front door: it is where the dashboard opens, and it links to every other
page. Streamlit's own sidebar menu is hidden, so Home's tiles -- and the logo at the top
of every other page, which links back -- are the way around.

The pages are built from absolute paths so that a link resolves even when a page script
runs on its own (as the page tests do), not only under app.py.
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st
from streamlit.navigation.page import StreamlitPage

PAGES_DIR = Path(__file__).resolve().parents[1] / "pages"

# key: (file, title, Material icon, one line on what the page is for)
PAGE_SPECS: dict[str, tuple[str, str, str, str]] = {
    "home": ("home.py", "Home", ":material/home:", "The latest run at a glance."),
    "map": ("map_view.py", "Map View", ":material/map:",
            "Every apartment on a map. Click one to see what's around it."),
    "list": ("list_view.py", "List View", ":material/table_rows:",
             "Every apartment in a table you can filter and sort."),
    "settings": ("settings.py", "Settings", ":material/tune:",
                 "Your commute destinations and the display thresholds."),
    "admin": ("admin.py", "Admin", ":material/admin_panel_settings:",
              "Run the pipeline, upload datasets and export the data."),
}


def page(key: str) -> StreamlitPage:
    file, title, icon, _ = PAGE_SPECS[key]
    return st.Page(
        PAGES_DIR / file, title=title, icon=icon,
        url_path=file.removesuffix(".py"), default=(key == "home"),
    )


def url_paths() -> list[str]:
    """Every page's URL path as the browser sees it: Home is the root."""
    return ["/"] + [f"/{file.removesuffix('.py')}" for key, (file, *_) in PAGE_SPECS.items()
                    if key != "home"]


def tile(key: str, group: str) -> None:
    """A page as a tile: icon, name and one line underneath. The whole tile is the link,
    and `group` ("explore" or "customize") picks its fill (both in brand._style)."""
    _, title, icon, blurb = PAGE_SPECS[key]
    with st.container(border=True, key=f"tile-{group}-{key}"):
        st.page_link(page(key), label=title, icon=icon)
        st.caption(blurb)


def render() -> None:
    st.navigation([page(key) for key in PAGE_SPECS], position="hidden").run()
