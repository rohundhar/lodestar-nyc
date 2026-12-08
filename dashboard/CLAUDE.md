# dashboard/ — `rentsearch_dashboard` (UI only)

## Rules

- **Edit only files under `dashboard/`.**
- **Learn what data exists from `core/rentsearch/api.py` and `api_models.py`, and open
  nothing else in core.** Those two files are the whole contract. If you need data the
  API doesn't offer yet, say so — adding a read function there is a small core commit,
  and reaching around the API fails `lint-imports`.
- **Never open SQLite, and never import `sqlite3`.** Every read and write goes through
  `rentsearch.api`.
- **Nothing heavy runs in this process.** Admin actions only queue a job; the separate
  `rentsearch worker` process runs it. A reloading page must not be able to stop or
  corrupt a pipeline run.

## Run against the demo database — no API keys needed

```
make dashboard-demo  # seed data/demo.db and open the dashboard on it
make demo-db         # just (re)seed it: 8 listings, runs, jobs, both full and empty states
make worker-fake     # completes queued jobs instantly, canned results
make dashboard       # the REAL database, from RENTSEARCH_DB
```

## Layout

`app.py` and `pages/*.py` are **thin shims** — each one imports a `render()` and calls
it. All real UI code lives in the `rentsearch_dashboard` package:

```
app.py              -> navigation.py   the router: opens on Home, menu hidden
pages/home.py       -> home.py         Home: best/worst value, Explore/Customize tiles, last run
pages/map_view.py   -> map_view.py     "Map View": click a dot to select
pages/list_view.py  -> listings.py     "List View": the table
pages/settings.py   -> settings_view.py
pages/admin.py      -> admin.py
                       detail.py       one listing, in full (map and table share it)
                       components.py   formatting, badges, the category encoding
                       brand.py        header: logo (links Home), Light/Dark toggle, shared CSS
                       assets/         brand files as supplied: logo, icon, palette.css
```

Streamlit's sidebar menu is hidden: Home links to every page, and the logo on every
other page links back. **A new page goes in `navigation.PAGE_SPECS`** (a file in `pages/`
alone is not picked up) and gets a tile on Home.

**Keep it that way.** A Streamlit page is a loose script, not a module of the package,
so `lint-imports` cannot see it — a forbidden import made from a page would slip past
the layer contract. Putting the code in the package is what keeps it covered.
(`core/tests/test_layer_boundary.py` also parses the pages' imports as a backstop.)

**Colours come from the brand palette** (`assets/palette.css`): Streamlit's own colours
from `[theme.light]`/`[theme.dark]` in `.streamlit/config.toml`, the rest from
`brand._style()`, which gets the current theme from `st.context.theme`. Don't hard-code a
colour that only works on one of the two backgrounds. The map's rent-band colours (the
green / grey / red apartment dots) are the exception: they are data, not brand.

**The category encoding is not cosmetic.** A map is an "all pairs" form: any two pins can
end up side by side, so every pair of colours has to be separable, not just neighbours in
a legend -- and seven category colours fail that (green/orange collapses to ΔE 3.6 for
protanopia). So a pin is its **emoji** (`components.CATEGORY_GLYPH`) on a plain white
chip, with no category colour. Keep it that way: if you add a category, give it an emoji,
and add nothing that tells categories apart by colour alone.

Near/ok/far badge thresholds come from `api.ui_config()`, not from `config.yaml` directly.

Widgets that render more than once per page need an explicit `key=`; Streamlit derives
widget IDs from their arguments, so two identical widgets collide and raise.

## Finish with

```
make check        # dashboard/tests + the layer contract
```

Page tests use Streamlit's `AppTest` against `data/demo.db`.
