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
app.py              -> map_view.py     the PRIMARY view: click a dot to select
pages/1_Listings.py -> listings.py     the table
pages/2_Settings.py -> settings_view.py
pages/3_Overview.py -> home.py
pages/9_Admin.py    -> admin.py
                       detail.py       one listing, in full (map and table share it)
                       components.py   formatting, badges, the category encoding
```

**Keep it that way.** A Streamlit page is a loose script, not a module of the package,
so `lint-imports` cannot see it — a forbidden import made from a page would slip past
the layer contract. Putting the code in the package is what keeps it covered.
(`core/tests/test_layer_boundary.py` also parses the pages' imports as a backstop.)

**The category encoding is not cosmetic.** A map is an "all pairs" form: any two pins
can end up side by side, so every pair of colours has to be separable, not just
neighbours in a legend. The palette validator fails on seven categories and no subset of
seven passes -- green/orange collapses to ΔE 3.6 for protanopia. So `components.py` gives
each category a **glyph**, which carries identity, and colour only supports it. Keep it
that way: if you add a category, give it a glyph.

Near/ok/far badge thresholds come from `api.ui_config()`, not from `config.yaml` directly.

Widgets that render more than once per page need an explicit `key=`; Streamlit derives
widget IDs from their arguments, so two identical widgets collide and raise.

## Finish with

```
make check        # dashboard/tests + the layer contract
```

Page tests use Streamlit's `AppTest` against `data/demo.db`.
