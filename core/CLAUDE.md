# core/ — `rentsearch` (data, agent and tool layers)

## Rules

- **Never edit `dashboard/`.** That package is someone else's work surface.
- **Keep `api.py` backward-compatible.** Pages depend on it. Removing or renaming a
  view-model field is a breaking change: bump `API_VERSION` in `api.py` and update the
  contract snapshot in the same commit. Adding a read function or an optional field is
  not breaking — ship it as its own small commit.
- **Only core writes to SQLite.** The job worker runs the pipeline and every admin job;
  the command functions in `api.py` are the only other writers (destinations, job queue,
  validated uploads). Reads in `api.py` go through a read-only connection.
- **Scans never raise.** Return a partial result plus `errors: list[ScanError]`.
- **No LLM inside a tool.** `tools/` are thin typed clients. Every Claude call goes
  through `llm.py`, which returns a validated Pydantic object.

## Layout

`api.py` `api_models.py` — the only modules the dashboard may import
`config.py` `models.py` `store.py` `llm.py` — foundation
`jobs.py` `worker.py` `exports.py` — background jobs
`db_export.py` `db_import.py` — move the database to another machine (WAL-safe)
`ingest/` `geo/` — alerts in, addresses resolved
`tools/` — one thin client per data source
`scans/` — building, environment, commute, comparison
`report/` — flags (code) and summary (Claude)
`setup/` — one builder per file in `data/static/`
`orchestrator.py` `cli.py`

All four builders are implemented (`subway.py`, `flood.py`, `rent_stab.py`,
`westegg.py`). `westegg` is the odd one: its source is a web page, not a dataset, so it
reads the page through a `Recipe` (`setup/westegg_recipe.py`), and only when that recipe
stops fitting does Claude write a new one (`setup/westegg_repair.py`). The data itself
is always extracted and checked by code. Two rules learned the hard way:

- **A builder's job must never be queued by name in a test.** The moment a placeholder
  becomes real, any test naming it downloads tens of megabytes inside `make check`.
  `tests/test_worker.py` has a structural guard; find the placeholder dynamically.
- **Validate against an independent oracle, not a fixture.** Flood geometry is checked
  against FEMA's own point query, and constructed BBLs against NYC GeoSearch. Both are
  `live` tests, and both found things fixtures could not: a wrong BBL fails *silently*,
  since every lookup simply reports "not on the list".

A builder never writes to the live path. It hands its content to `setup/install.py`,
which stages it beside the target, applies that file's contract from `static_checks.py`,
keeps the old file as a backup and only then swaps -- so a bad download cannot replace
working data. A dataset arriving later than the listings also needs a fill-in path (see
`orchestrator.backfill_subway`): re-scanning would pay the environment agent again for
judgements that are still cached and still correct.

## Finish with

```
make check        # core/tests + the layer contract
```

Tests run offline: HTTP is mocked with `respx` from `core/tests/fixtures/api/`, and
Claude is replaced by a `FakeLLM` keyed by module + scenario name. Mark anything that
needs the network `@pytest.mark.live`.
