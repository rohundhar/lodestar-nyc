# RentSearchV2 dev commands.
.PHONY: setup sync test test-live lint check doctor run worker worker-fake dashboard \
        dashboard-demo demo-db export-db import-db test-transfer unhide

# --no-sync matters: a plain `uv run` re-syncs first, which re-applies the hidden flag
# described under `unhide` and breaks `import rentsearch` again.
PY := uv run --no-sync

# Belt and braces. `unhide` repairs the editable install, but PYTHONPATH makes both
# packages importable even when the .pth files are hidden again behind our back, so no
# target depends on that repair having worked.
export PYTHONPATH := core:dashboard

## Install both packages and the dev tools.
setup sync:
	uv sync
	@$(MAKE) --no-print-directory unhide

# uv marks the editable-install .pth files with macOS's UF_HIDDEN flag, and CPython's
# site.py deliberately skips hidden .pth files -- so without this, `import rentsearch`
# fails everywhere except under pytest, which puts core/ on sys.path itself. Every
# target that needs a real import depends on this; it is idempotent and instant.
unhide:
	@if [ "`uname`" = "Darwin" ]; then \
		chflags nohidden .venv/lib/python3.12/site-packages/_editable_impl_rentsearch.pth; \
		chflags nohidden .venv/lib/python3.12/site-packages/_editable_impl_rentsearch_dashboard.pth; \
	fi

## The offline suite plus the layer contract -- the default gate.
check: test lint

test: unhide
	$(PY) pytest

test-live: unhide
	$(PY) pytest -m live

lint: unhide
	$(PY) lint-imports

doctor: unhide
	$(PY) rentsearch doctor

run: unhide
	$(PY) rentsearch run

worker: unhide
	$(PY) rentsearch worker

# For UI work: completes queued jobs instantly with canned results (phase 8).
worker-fake: unhide
	$(PY) rentsearch worker --fake

demo-db: unhide
	$(PY) rentsearch demo-db

## Move your data to another machine: export here, copy the file and .env, import there.
## Safe while the worker runs; writes data/exports/rentsearch-<time>.db.
export-db: unhide
	$(PY) rentsearch export-db

## make import-db FILE=path/to/rentsearch-<time>.db   (the old database is kept as .bak)
import-db: unhide
	@if [ -z "$(FILE)" ]; then echo "usage: make import-db FILE=path/to/export.db" >&2; exit 2; fi
	$(PY) rentsearch import-db "$(FILE)"

## Rehearse a move of your real database into a throwaway workspace, and compare.
## Only reads data/rentsearch.db (its files are fingerprinted before and after).
test-transfer: unhide
	RENTSEARCH_TRANSFER_SOURCE=data/rentsearch.db $(PY) pytest -q -rs \
		core/tests/test_db_move.py core/tests/test_db_transfer.py

# Uses whatever RENTSEARCH_DB says (data/rentsearch.db from .env by default), so this
# shows your real listings. For the sample data, use dashboard-demo.
dashboard: unhide
	$(PY) streamlit run dashboard/app.py

## The dashboard on the seeded sample database -- needs no API keys.
dashboard-demo: unhide demo-db
	RENTSEARCH_DB=data/demo.db $(PY) streamlit run dashboard/app.py
