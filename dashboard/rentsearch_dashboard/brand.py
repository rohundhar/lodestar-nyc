"""The RentSearch header: logo, Light/Dark toggle, and the styling every page shares.

On every page but Home the logo is a link to Home. The sidebar menu is hidden (see
navigation), so the logo is the way back.

The logo and icon are the brand files in assets/, kept exactly as supplied. The logo is
drawn inline, not as an <img>, so its "Rent" can take the theme's text colour (ink on
cream, cream on ink) and so the page tests can tell it apart from a listing's photo.

Colours are the palette in assets/palette.css. Streamlit's own colours come from the
[theme.light] and [theme.dark] sections of .streamlit/config.toml; the CSS here only
styles what Streamlit has no theme option for (tiles, cards, the logo).
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path

import streamlit as st

ASSETS = Path(__file__).resolve().parent / "assets"
LOGO_FILE = ASSETS / "rentsearch-logo.svg"
ICON_FILE = ASSETS / "rentsearch-icon.svg"

# assets/palette.css
CREAM = "#FAF7EF"
INK = "#161616"
MAGENTA = "#C01F7B"
BLUE = "#2C4ACC"
PERIWINKLE = "#B1C0E7"
TAN = "#D6B890"

# The two views: less room above the title, so it sits level with the sidebar's first
# heading (which starts right under the sidebar header, where the logo is).
SIDEBAR_PAGE_STYLE = """
<style>
[data-testid="stMainBlockContainer"] { padding-top:1.7rem; }
</style>
"""

# Near / ok / far, for the time cells of the List View: green, yellow and red pulled
# toward the palette -- a sage, a butter from the tan, a rose from the magenta -- so the
# table reads as a heatmap without shouting. Light fills carry ink text; dark fills are
# deep enough to carry cream. The minutes are always written in the cell too, so the
# colour is never the only way to tell.
HEAT: dict[str, dict[str, tuple[str, str]]] = {   # theme -> badge -> (fill, text)
    "light": {"near": ("#D3E6C8", INK), "ok": ("#F3E1B0", INK), "far": ("#F2BFCF", INK)},
    "dark": {"near": ("#2F4A34", CREAM), "ok": ("#5A4C24", CREAM), "far": ("#62264A", CREAM)},
}

THEMES = ("light", "dark")
STICKY_KEY = "rs-sticky-header"
THEME_KEY = "theme_toggle"
SWITCH_KEY = "theme_switch_to"
# Where Streamlit keeps the Light/Dark choice in the browser. There is no Python call to
# change the theme, so the toggle writes this and reloads. The key is Streamlit's own
# (frontend utils: `stActiveTheme-${pathname}-v2`) and may change on an upgrade; the ⋮
# menu's Settings > theme does the same job if the toggle ever stops working.
STORAGE_KEY = "stActiveTheme-{path}-v2"


# The wordmark is 34 units tall in the logo's 64-unit-high drawing. 79px tall puts it at
# 42px: 1.5 times the 28px section headings (Explore, Best value, ...).
LOGO_HEIGHT_PX = 79


@cache
def logo_svg() -> str:
    """The logo file, ready to inline: provenance metadata dropped (it is kept in the
    file), "Rent" set to follow the text colour, and sized for the header."""
    svg = LOGO_FILE.read_text()
    svg = re.sub(r"<metadata>.*?</metadata>", "", svg, flags=re.S)
    svg = svg.replace('fill="#161616"', 'fill="currentColor"')
    return svg.replace("<svg ", f'<svg class="rs-logo" height="{LOGO_HEIGHT_PX}" ', 1)


def current_theme() -> str:
    """"light" or "dark", as the browser is showing it. Light until the browser says."""
    kind = getattr(st.context.theme, "type", None)
    return kind if kind in THEMES else "light"


def _style(theme: str) -> str:
    dark = theme == "dark"
    accent = "#D93A92" if dark else MAGENTA  # matches primaryColor in config.toml
    # Tiles are outlines on the page's own colour: Explore in the logo's blue, Customize
    # in its pink -- border, icon and name alike -- so the two groups never blur.
    pink = accent
    # The rule between Explore and Customize.
    rule = "rgba(250,247,239,.28)" if dark else "rgba(22,22,22,.22)"
    return f"""
<style>
.rs-brand {{ display:inline-flex; align-items:center; text-decoration:none;
  color:inherit; margin:.25rem 0 .25rem; }}
/* Streamlit colours and underlines every link; the logo is not text to be read as one. */
a.rs-brand, a.rs-brand:hover, a.rs-brand:visited {{ color:inherit !important;
  text-decoration:none !important; }}
a.rs-brand:hover .rs-logo {{ opacity:.85; }}
.rs-logo {{ display:block; width:auto; overflow:visible; }}

/* The two views: "RentSearch" sits in the sidebar header, beside st.logo's mark (32px,
   at the header's left edge), and takes no room in the sidebar itself -- so the first
   heading there starts level with the page title. */
[data-testid="stSidebarUserContent"] {{ position:relative; }}
[data-testid="stSidebarUserContent"] [data-testid="stElementContainer"]:has(.rs-sidebar-word) {{
  height:0; margin-bottom:-1rem; overflow:visible; }}
.rs-sidebar-word {{ position:absolute; top:-3.85rem; left:2.6rem; font-weight:700;
  font-size:1.45rem; letter-spacing:-.02em; line-height:1; white-space:nowrap; }}

/* The page header stays put while the page scrolls: pinned just under Streamlit's own
   toolbar (3.75rem), on the page's colour so what scrolls beneath it is hidden. Sticky
   goes on Streamlit's wrapper around the container: the container alone is exactly as
   tall as its parent, so it would have no room to stick in. */
[data-testid="stLayoutWrapper"]:has(> .st-key-rs-sticky-header) {{ position:sticky;
  top:3.75rem; z-index:999; background:{CREAM if not dark else INK}; padding-bottom:.35rem; }}

/* A tile: an outlined container whose page link covers the whole tile, its name and
   icon large. */
[class*="st-key-tile-"] {{ position:relative; min-height:8.5rem; background:transparent;
  border-width:2px !important; border-style:solid !important;
  transition:transform .15s, box-shadow .15s; }}
[class*="st-key-tile-explore-"] {{ border-color:{BLUE} !important; }}
[class*="st-key-tile-customize-"] {{ border-color:{pink} !important; }}
[class*="st-key-tile-"]:hover {{ transform:translateY(-2px); }}
[class*="st-key-tile-explore-"]:hover {{ box-shadow:0 0 0 1px {BLUE}; }}
[class*="st-key-tile-customize-"]:hover {{ box-shadow:0 0 0 1px {pink}; }}
[class*="st-key-tile-"] [data-testid="stPageLink"] a {{ gap:.6rem; align-items:center; }}
[class*="st-key-tile-"] [data-testid="stPageLink"] a::after {{
  content:""; position:absolute; inset:0; }}
[class*="st-key-tile-"] [data-testid="stPageLink"] p {{ font-size:1.45rem; font-weight:700; }}
[class*="st-key-tile-"] [data-testid="stIconMaterial"] {{ font-size:2.1rem; }}
[class*="st-key-tile-explore-"] [data-testid="stPageLink"] p,
[class*="st-key-tile-explore-"] [data-testid="stIconMaterial"] {{ color:{BLUE} !important; }}
[class*="st-key-tile-customize-"] [data-testid="stPageLink"] p,
[class*="st-key-tile-customize-"] [data-testid="stIconMaterial"] {{ color:{pink} !important; }}

/* Captions -- the line under each heading and tile -- a step up from Streamlit's 14px. */
[data-testid="stCaptionContainer"] {{ font-size:1rem; }}

/* Home: a rule down the left of Customize, so Explore and Customize read as two groups. */
.st-key-rs-customize-group {{ border-left:2px solid {rule}; padding-left:2rem; }}

/* A listing card: cover photo on top. */
[data-testid="stMarkdownContainer"] img.rs-photo {{ width:100% !important;
  max-width:none !important; height:150px; object-fit:cover; border-radius:8px; display:block; }}
.rs-nophoto {{ width:100%; height:150px; border-radius:8px; display:flex;
  align-items:center; justify-content:center; background:rgba(128,128,128,.12);
  color:rgba(128,128,128,.9); font-size:.85rem; }}
</style>
"""


def _queue_switch() -> None:
    """on_change only: so a theme changed some other way (the ⋮ menu) is never undone."""
    st.session_state[SWITCH_KEY] = st.session_state.get(THEME_KEY)


def _switch_script(theme: str, paths: list[str]) -> str:
    keys = [STORAGE_KEY.format(path=path) for path in paths]
    return (
        "<script>(() => {"
        f"const keys = {json.dumps(keys)};"
        "keys.push(`stActiveTheme-${window.location.pathname}-v2`);"
        f"for (const key of keys) window.localStorage.setItem(key, {json.dumps(json.dumps(theme.title()))});"
        "window.location.reload();"
        "})();</script>"
    )


def _theme_toggle(paths: list[str]) -> None:
    switch_to = st.session_state.pop(SWITCH_KEY, None)
    if switch_to in THEMES and switch_to != current_theme():
        st.html(_switch_script(switch_to, paths), unsafe_allow_javascript=True)

    st.segmented_control(
        "Theme", THEMES, default=current_theme(), required=True, key=THEME_KEY,
        format_func=lambda t: {"light": ":material/light_mode: Light",
                               "dark": ":material/dark_mode: Dark"}[t],
        label_visibility="collapsed", on_change=_queue_switch,
    )


def _logo_markup(link_home: bool) -> str:
    svg = logo_svg()
    if link_home:
        # target=_self: Streamlit opens markdown links in a new tab otherwise.
        return f'<a class="rs-brand" href="/" target="_self" title="Home">{svg}</a>'
    return f'<span class="rs-brand">{svg}</span>'


WORDMARK = (
    '<a class="rs-brand rs-sidebar-word" href="/" target="_self" title="Home">'
    f'<span>Rent</span><span style="color:{MAGENTA}">Search</span></a>'
)


def header(*, title: str | None, link_home: bool, sidebar: bool, paths: list[str]) -> None:
    """The top of a page. `paths` are every page's URL path, so a theme choice holds on
    all of them.

    Pages without a sidebar: the logo, Light/Dark on the right, then the title (if any).

    Pages with one (the two views): the logo moves to the sidebar's top-left corner, so
    the sidebar's first heading and the page title start level with each other, and the
    title shares its row with Light/Dark. The logo there is in two parts: the mark is
    `st.logo` -- Streamlit's own slot, a link Home, and the icon left showing when the
    sidebar is collapsed -- and "RentSearch" beside it is live text. The logo file
    cannot be used whole: drawn as an image, its wordmark loses Figtree and cannot
    follow the theme's text colour.

    Either way the header -- logo and/or title, with Light/Dark -- stays pinned at the
    top as the page scrolls (STICKY_KEY, styled in _style).
    """
    st.markdown(_style(current_theme()), unsafe_allow_html=True)
    if sidebar:
        st.markdown(SIDEBAR_PAGE_STYLE, unsafe_allow_html=True)
        st.logo(str(ICON_FILE), size="large", icon_image=str(ICON_FILE))
        st.sidebar.markdown(WORDMARK, unsafe_allow_html=True)
        with st.container(key=STICKY_KEY):
            title_column, toggle_column = st.columns([4, 1], vertical_alignment="center")
            title_column.title(title)
            with toggle_column, st.container(horizontal=True, horizontal_alignment="right"):
                _theme_toggle(paths)
        return

    with st.container(key=STICKY_KEY):
        logo_column, toggle_column = st.columns([4, 1], vertical_alignment="center")
        logo_column.markdown(_logo_markup(link_home), unsafe_allow_html=True)
        with toggle_column, st.container(horizontal=True, horizontal_alignment="right"):
            _theme_toggle(paths)
        if title:
            st.title(title)
