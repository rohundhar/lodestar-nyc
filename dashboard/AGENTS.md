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
make dashboard      # Streamlit against data/demo.db
make demo-db        # (re)seed it with sample listings, runs and jobs
make worker-fake    # completes queued jobs instantly, canned results
```

## Layout

`app.py` — entry point
`pages/` — `1_Listings.py` `2_Map.py` `3_Settings.py` `9_Admin.py`
`components/` — shared widgets

Near/ok/far badge thresholds come from the API, not from `config.yaml` directly.

## Finish with

```
make check        # dashboard/tests + the layer contract
```

Page tests use Streamlit's `AppTest` against `data/demo.db`.
