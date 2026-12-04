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
app.py                              -> rentsearch_dashboard/home.py
pages/1_Listings.py                 -> rentsearch_dashboard/listings.py
pages/2_Map.py                      -> rentsearch_dashboard/map_view.py
pages/3_Settings.py                 -> rentsearch_dashboard/settings_view.py
pages/9_Admin.py                    -> rentsearch_dashboard/admin.py
                                       rentsearch_dashboard/components.py  (shared)
```

**Keep it that way.** A Streamlit page is a loose script, not a module of the package,
so `lint-imports` cannot see it — a forbidden import made from a page would slip past
the layer contract. Putting the code in the package is what keeps it covered.
(`core/tests/test_layer_boundary.py` also parses the pages' imports as a backstop.)

Near/ok/far badge thresholds come from `api.ui_config()`, not from `config.yaml` directly.

Widgets that render more than once per page need an explicit `key=`; Streamlit derives
widget IDs from their arguments, so two identical widgets collide and raise.

## Finish with

```
make check        # dashboard/tests + the layer contract
```

Page tests use Streamlit's `AppTest` against `data/demo.db`.
