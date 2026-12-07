# RentSearchV2 — repository map

Reads NYC apartment-alert emails, researches every new listing from public data and
Google Maps, and publishes a local dashboard. Never scrapes listing sites.

Authoritative design: `Documents/Design Doc.pdf` (scope, architecture, data sources) and
`Documents/Technical Spec.pdf` (modules, types, storage, tests, build order).

## Two packages, one direction

| Directory | Package | Holds | May import |
|---|---|---|---|
| `core/` | `rentsearch` | data, agent and tool layers | anything in `rentsearch` |
| `dashboard/` | `rentsearch_dashboard` | UI only | **only** `rentsearch.api` and `rentsearch.api_models` |

Core never imports the dashboard. Both directions are enforced by `.importlinter`;
`uv run lint-imports` runs with the tests, so a forbidden import fails the build.

**Work in one package.** See `core/CLAUDE.md` or `dashboard/CLAUDE.md` for the rules
that apply inside each.

## Layout

```
config.yaml          thresholds and model choices (secrets go in .env)
data/static/         datasets built by the setup jobs; read-only at runtime
data/rentsearch.db   everything the pipeline produces
data/demo.db         seeded database for UI work; needs no API keys
core/rentsearch/     api.py api_models.py config.py models.py store.py llm.py
                     jobs.py worker.py exports.py orchestrator.py cli.py
                     demo.py doctor.py static_checks.py progress.py
                     db_export.py db_import.py
                     ingest/ geo/ tools/ scans/ report/ setup/
dashboard/           app.py pages/ rentsearch_dashboard/
launchd/             the two background jobs, and install.sh
```

## Commands

Use the Makefile, not bare `uv run`. A plain `uv run` re-syncs, and uv marks the
editable-install `.pth` files hidden, which CPython's `site.py` then skips -- so
`import rentsearch` breaks. `make` passes `--no-sync`, sets `PYTHONPATH` and repairs
the flag.

```
make setup        # install both packages + dev tools
make check        # the gate: offline tests + the layer contract
make test         # offline only (respx + FakeLLM)
make test-live    # hits real services; needs .env
make lint         # the layer contract
make doctor       # check secrets, APIs and static files
make run          # one pipeline run
make worker       # job worker (launchd keeps this alive)
make dashboard    # Streamlit, localhost only
make demo-db      # seed data/demo.db: 8 listings, no API keys needed
make export-db    # snapshot the database to data/exports/ (WAL-safe)
make import-db FILE=...  # install an export; the old database becomes .bak-<time>
```

`./rentsearch <command>` is the same CLI with arguments:
`doctor [--offline]`, `run [--direct]`, `worker [--fake|--once]`, `rescan <id>`,
`backfill-photos [--refresh]`,
`destination add|list|remove`, `demo-db`, `export-db [-o PATH]`, `import-db <file>`,
`setup <name>`.

## Conventions

- Every module boundary is a Pydantic model from `core/rentsearch/models.py`.
- Datetimes are timezone-aware `America/New_York`, stored as ISO-8601 **with offset**.
- Scans never raise: they return a partial result plus `errors`, so one bad listing
  or API never stops a run.
- Each module is one file with one public function.
- `# SPEC:` comments mark the places where the implementation knowingly departs from
  the Technical Spec, and why.
