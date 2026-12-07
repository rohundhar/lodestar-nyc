"""SQLite persistence. Only core writes here.

The job worker (which runs the pipeline and every admin job) and the command functions
in api.py are the only writers; api.py reads through a read-only connection.

# SPEC: three schema changes against the spec's DDL, each needed to make a behavior the
# spec promises actually implementable:
#   * `alerts` gains html/text/fetched_from. Without a stored body, "a failed parse is
#     retried on the next run, up to 3 times" and the `reparse_failed` job cannot work,
#     because the orchestrator skips any Message-ID already in `alerts`.
#   * `llm_calls` gains cost_usd, because RunStatus.claude_cost_usd and the llm_costs
#     export have no other source.
#   * `address_aliases` and `neighborhood_aliases` are new. The first keeps one building
#     on one building_key even if GeoSearch misses its BBL once; the second replaces
#     runtime writes to data/static/neighborhood_aliases.csv, which is declared
#     read-only at runtime and can be replaced concurrently by an admin upload.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from . import config
from .jobs import JobLogLine, JobRun
from .models import (
    BuildingScan,
    CommuteTime,
    Destination,
    EnrichedListing,
    EnvironmentScan,
    Listing,
    Location,
    RunSummary,
    normalize_address,
    now_nyc,
    to_nyc,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT CHECK (status IN ('running','ok','partial','failed')), counts_json TEXT, errors_json TEXT);

CREATE TABLE IF NOT EXISTS alerts (message_id TEXT PRIMARY KEY, source_key TEXT, source_label TEXT,
  source_known INTEGER, sender TEXT, received_at TEXT, subject TEXT,
  fetched_from TEXT CHECK (fetched_from IN ('inbox','label','both')),
  html TEXT, text TEXT,
  parse_status TEXT CHECK (parse_status IN ('pending','ok','failed')), attempts INTEGER DEFAULT 0,
  listing_count INTEGER, run_id TEXT REFERENCES runs(run_id));
CREATE INDEX IF NOT EXISTS alerts_by_parse_status ON alerts(parse_status, attempts);

CREATE TABLE IF NOT EXISTS listings (listing_id TEXT PRIMARY KEY, building_key TEXT NOT NULL,
  data_json TEXT NOT NULL, first_seen TEXT, last_seen TEXT);
CREATE INDEX IF NOT EXISTS listings_by_building ON listings(building_key);

CREATE TABLE IF NOT EXISTS building_scans (building_key TEXT PRIMARY KEY, data_json TEXT, scanned_at TEXT);
CREATE TABLE IF NOT EXISTS environment_scans (building_key TEXT PRIMARY KEY, data_json TEXT, scanned_at TEXT);

CREATE TABLE IF NOT EXISTS destinations (destination_id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  address TEXT NOT NULL, lat REAL NOT NULL, lng REAL NOT NULL, updated_at TEXT);

CREATE TABLE IF NOT EXISTS commutes (building_key TEXT, destination_id INTEGER REFERENCES destinations(destination_id)
  ON DELETE CASCADE, data_json TEXT, computed_at TEXT,
  PRIMARY KEY (building_key, destination_id));

CREATE TABLE IF NOT EXISTS enriched (listing_id TEXT PRIMARY KEY REFERENCES listings(listing_id),
  run_id TEXT, data_json TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS jobs (job_id TEXT PRIMARY KEY, name TEXT NOT NULL, params_json TEXT,
  status TEXT CHECK (status IN ('queued','running','succeeded','failed','needs_manual','cancelled')),
  queued_at TEXT, started_at TEXT, finished_at TEXT, summary TEXT, artifacts_json TEXT,
  error TEXT, cancel_requested INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status, queued_at);

CREATE TABLE IF NOT EXISTS job_logs (job_id TEXT REFERENCES jobs(job_id), seq INTEGER, ts TEXT,
  level TEXT, message TEXT, PRIMARY KEY (job_id, seq));

CREATE TABLE IF NOT EXISTS geocode_cache (query TEXT PRIMARY KEY, data_json TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS llm_calls (id INTEGER PRIMARY KEY, run_id TEXT, module TEXT, model TEXT,
  input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER, ok INTEGER,
  cost_usd REAL, created_at TEXT);

CREATE TABLE IF NOT EXISTS address_aliases (normalized_address TEXT PRIMARY KEY,
  bbl TEXT, building_key TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS address_aliases_by_bbl ON address_aliases(bbl);

CREATE TABLE IF NOT EXISTS neighborhood_aliases (google_name TEXT PRIMARY KEY,
  westegg_name TEXT, confidence TEXT, source TEXT, created_at TEXT);
"""

CacheName = Literal["building", "environment", "commute"]


def _iso(value: datetime | None) -> str | None:
    return to_nyc(value).isoformat() if value else None


def _dt(value: str | None) -> datetime | None:
    return to_nyc(datetime.fromisoformat(value)) if value else None


class Store:
    """A repository over one SQLite file."""

    def __init__(self, path: Path, readonly: bool = False):
        self.path = path
        self.readonly = readonly
        if readonly:
            uri = f"file:{path}?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # A mode=ro connection cannot create -wal/-shm, so WAL is set at init by a
        # writer; every connection still needs its own busy_timeout and foreign_keys.
        self.db.execute("PRAGMA busy_timeout = 10000")
        self.db.execute("PRAGMA foreign_keys = ON")
        if not readonly:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _write(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        if self.readonly:
            raise PermissionError("this Store is read-only")
        cur = self.db.execute(sql, params)
        self.db.commit()
        return cur

    # ---------- runs ----------

    def start_run(self) -> RunSummary:
        run = RunSummary(run_id=uuid.uuid4().hex[:12], status="running", started_at=now_nyc())
        self._write(
            "INSERT INTO runs (run_id, started_at, status, counts_json, errors_json)"
            " VALUES (?,?,?,?,?)",
            (run.run_id, _iso(run.started_at), "running", "{}", "[]"),
        )
        return run

    def finish_run(self, run: RunSummary) -> RunSummary:
        run.finished_at = now_nyc()
        if run.status == "running":
            run.status = "partial" if run.errors else "ok"
        self._write(
            "UPDATE runs SET finished_at=?, status=?, counts_json=?, errors_json=? WHERE run_id=?",
            (
                _iso(run.finished_at),
                run.status,
                json.dumps(run.counts),
                json.dumps(run.errors),
                run.run_id,
            ),
        )
        return run

    def last_successful_run_at(self) -> datetime | None:
        row = self.db.execute(
            "SELECT started_at FROM runs WHERE status IN ('ok','partial')"
            " ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        return _dt(row["started_at"]) if row else None

    def latest_run(self) -> RunSummary | None:
        row = self.db.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return RunSummary(
            run_id=row["run_id"],
            status=row["status"],
            started_at=_dt(row["started_at"]),
            finished_at=_dt(row["finished_at"]),
            counts=json.loads(row["counts_json"] or "{}"),
            errors=json.loads(row["errors_json"] or "[]"),
        )

    # ---------- alerts ----------

    def has_alert(self, message_id: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM alerts WHERE message_id=?", (message_id,)
            ).fetchone()
            is not None
        )

    def save_alert(self, alert: Any, run_id: str | None = None) -> None:
        """Record an alert as pending. Body is kept so a failed parse can be retried."""
        self._write(
            "INSERT OR REPLACE INTO alerts (message_id, source_key, source_label, source_known,"
            " sender, received_at, subject, fetched_from, html, text, parse_status,"
            " attempts, listing_count, run_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,"
            " COALESCE((SELECT parse_status FROM alerts WHERE message_id=?), 'pending'),"
            " COALESCE((SELECT attempts FROM alerts WHERE message_id=?), 0), ?, ?)",
            (
                alert.message_id,
                alert.source.key,
                alert.source.label,
                int(alert.source.known),
                alert.source.sender,
                _iso(alert.received_at),
                alert.subject,
                alert.fetched_from,
                alert.html,
                alert.text,
                alert.message_id,
                alert.message_id,
                None,
                run_id,
            ),
        )

    def mark_alert_parsed(self, message_id: str, listing_count: int) -> None:
        self._write(
            "UPDATE alerts SET parse_status='ok', listing_count=? WHERE message_id=?",
            (listing_count, message_id),
        )

    def mark_alert_failed(self, message_id: str) -> None:
        self._write(
            "UPDATE alerts SET parse_status='failed', attempts=attempts+1 WHERE message_id=?",
            (message_id,),
        )

    def mark_alerts_processed(self, message_ids: Iterable[str], listing_counts: dict[str, int]) -> None:
        """# SPEC: takes only the alerts that parsed. The spec marks every alert in the
        # run, which would retire failures on their first attempt and make both
        # `reparse_failed` and "retried up to 3 times" unreachable.
        """
        for message_id in message_ids:
            self.mark_alert_parsed(message_id, listing_counts.get(message_id, 0))

    def alerts_needing_parse(self, max_attempts: int = 3) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM alerts WHERE parse_status='pending'"
            "    OR (parse_status='failed' AND attempts < ?)"
            " ORDER BY received_at",
            (max_attempts,),
        ).fetchall()
        return [dict(r) for r in rows]

    def parsed_alerts(self) -> list[dict[str, Any]]:
        """Alerts that parsed into at least one listing, oldest first, bodies included."""
        rows = self.db.execute(
            "SELECT * FROM alerts WHERE parse_status='ok' AND listing_count > 0"
            " ORDER BY received_at"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- building keys ----------

    def resolve_building_key(self, location: Location) -> str:
        """One building, one key — even if GeoSearch misses its BBL on some sightings.

        # SPEC: the spec derives `building_key` as "bbl, else sha1(address)", which mints
        # a second key for the same building whenever the BBL lookup fails, splitting the
        # primary keys of building_scans, environment_scans and commutes.
        """
        from .models import sha1_key

        norm = normalize_address(location.formatted_address)
        row = self.db.execute(
            "SELECT building_key FROM address_aliases WHERE normalized_address=?", (norm,)
        ).fetchone()
        if row:
            if location.bbl:
                self._write(
                    "UPDATE address_aliases SET bbl=? WHERE normalized_address=? AND bbl IS NULL",
                    (location.bbl, norm),
                )
            return row["building_key"]

        if location.bbl:
            row = self.db.execute(
                "SELECT building_key FROM address_aliases WHERE bbl=? LIMIT 1", (location.bbl,)
            ).fetchone()
            key = row["building_key"] if row else location.bbl
        else:
            key = sha1_key(norm)

        self._write(
            "INSERT OR REPLACE INTO address_aliases (normalized_address, bbl, building_key)"
            " VALUES (?,?,?)",
            (norm, location.bbl, key),
        )
        return key

    # ---------- listings ----------

    def get_listing(self, listing_id: str) -> Listing | None:
        row = self.db.execute(
            "SELECT data_json FROM listings WHERE listing_id=?", (listing_id,)
        ).fetchone()
        return Listing.model_validate_json(row["data_json"]) if row else None

    def listings_in_building(self, building_key: str) -> list[Listing]:
        rows = self.db.execute(
            "SELECT data_json FROM listings WHERE building_key=?", (building_key,)
        ).fetchall()
        return [Listing.model_validate_json(r["data_json"]) for r in rows]

    def save_listing(self, listing: Listing) -> None:
        self._write(
            "INSERT OR REPLACE INTO listings (listing_id, building_key, data_json, first_seen, last_seen)"
            " VALUES (?,?,?,?,?)",
            (
                listing.listing_id,
                listing.building_key,
                listing.model_dump_json(),
                _iso(listing.first_seen),
                _iso(listing.last_seen),
            ),
        )

    def all_listings(self) -> list[Listing]:
        rows = self.db.execute("SELECT data_json FROM listings ORDER BY last_seen DESC").fetchall()
        return [Listing.model_validate_json(r["data_json"]) for r in rows]

    # ---------- cached scans ----------

    def _ttl_days(self, cache: CacheName) -> int:
        ttl = config.load_config().cache_ttl_days
        return {"building": ttl.building, "environment": ttl.environment, "commute": ttl.commute}[cache]

    def _fresh(self, scanned_at: datetime | None, cache: CacheName) -> bool:
        if scanned_at is None:
            return False
        return now_nyc() - scanned_at < timedelta(days=self._ttl_days(cache))

    def get_building_scan(self, building_key: str) -> BuildingScan | None:
        row = self.db.execute(
            "SELECT data_json, scanned_at FROM building_scans WHERE building_key=?", (building_key,)
        ).fetchone()
        if not row or not self._fresh(_dt(row["scanned_at"]), "building"):
            return None
        return BuildingScan.model_validate_json(row["data_json"])

    def save_building_scan(self, scan: BuildingScan) -> None:
        self._write(
            "INSERT OR REPLACE INTO building_scans (building_key, data_json, scanned_at) VALUES (?,?,?)",
            (scan.building_key, scan.model_dump_json(), _iso(scan.scanned_at)),
        )

    def get_environment_scan(self, building_key: str) -> EnvironmentScan | None:
        row = self.db.execute(
            "SELECT data_json, scanned_at FROM environment_scans WHERE building_key=?",
            (building_key,),
        ).fetchone()
        if not row or not self._fresh(_dt(row["scanned_at"]), "environment"):
            return None
        return EnvironmentScan.model_validate_json(row["data_json"])

    def save_environment_scan(self, scan: EnvironmentScan) -> None:
        self._write(
            "INSERT OR REPLACE INTO environment_scans (building_key, data_json, scanned_at)"
            " VALUES (?,?,?)",
            (scan.building_key, scan.model_dump_json(), _iso(scan.scanned_at)),
        )

    def building_keys_with_scans(self) -> list[str]:
        rows = self.db.execute(
            "SELECT building_key FROM building_scans ORDER BY building_key"
        ).fetchall()
        return [r["building_key"] for r in rows]

    def building_keys_with_environment(self) -> list[str]:
        rows = self.db.execute(
            "SELECT building_key FROM environment_scans ORDER BY building_key"
        ).fetchall()
        return [r["building_key"] for r in rows]

    def clear_cache(self, cache: CacheName, building_keys: Sequence[str] | None = None) -> int:
        table = {
            "building": "building_scans",
            "environment": "environment_scans",
            "commute": "commutes",
        }[cache]
        if building_keys is None:
            cur = self._write(f"DELETE FROM {table}")
        else:
            marks = ",".join("?" * len(building_keys))
            cur = self._write(f"DELETE FROM {table} WHERE building_key IN ({marks})", building_keys)
        return cur.rowcount

    def needs_scan(self, listing: Listing) -> bool:
        """New listings, and listings whose building or environment cache has expired."""
        enriched = self.db.execute(
            "SELECT 1 FROM enriched WHERE listing_id=?", (listing.listing_id,)
        ).fetchone()
        if not enriched:
            return True
        return (
            self.get_building_scan(listing.building_key) is None
            or self.get_environment_scan(listing.building_key) is None
        )

    def enriched_listing_ids(self) -> set[str]:
        """Listings that have been researched at least once."""
        rows = self.db.execute("SELECT listing_id FROM enriched").fetchall()
        return {r["listing_id"] for r in rows}

    # ---------- destinations ----------

    def destinations(self) -> list[Destination]:
        rows = self.db.execute("SELECT * FROM destinations ORDER BY destination_id").fetchall()
        return [
            Destination(
                destination_id=r["destination_id"],
                name=r["name"],
                address=r["address"],
                lat=r["lat"],
                lng=r["lng"],
                updated_at=_dt(r["updated_at"]),
            )
            for r in rows
        ]

    def save_destination(self, dest: Destination) -> Destination:
        self._write(
            "INSERT OR REPLACE INTO destinations (destination_id, name, address, lat, lng, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                dest.destination_id or None,
                dest.name,
                dest.address,
                dest.lat,
                dest.lng,
                _iso(dest.updated_at),
            ),
        )
        if not dest.destination_id:
            row = self.db.execute("SELECT last_insert_rowid() AS id").fetchone()
            dest = dest.model_copy(update={"destination_id": row["id"]})
        return dest

    def delete_destination(self, destination_id: int) -> None:
        self._write("DELETE FROM destinations WHERE destination_id=?", (destination_id,))

    def count_destinations(self) -> int:
        return self.db.execute("SELECT COUNT(*) AS n FROM destinations").fetchone()["n"]

    # ---------- commutes ----------

    def get_commute(self, building_key: str, destination: Destination) -> CommuteTime | None:
        row = self.db.execute(
            "SELECT data_json, computed_at FROM commutes WHERE building_key=? AND destination_id=?",
            (building_key, destination.destination_id),
        ).fetchone()
        if not row:
            return None
        computed_at = _dt(row["computed_at"])
        # Editing a destination's address bumps updated_at, which invalidates its rows.
        if computed_at is None or computed_at < destination.updated_at:
            return None
        if not self._fresh(computed_at, "commute"):
            return None
        return CommuteTime.model_validate_json(row["data_json"])

    def save_commute(self, building_key: str, commute: CommuteTime) -> None:
        self._write(
            "INSERT OR REPLACE INTO commutes (building_key, destination_id, data_json, computed_at)"
            " VALUES (?,?,?,?)",
            (
                building_key,
                commute.destination_id,
                commute.model_dump_json(),
                _iso(commute.computed_at),
            ),
        )

    def commutes_for(self, building_key: str) -> list[CommuteTime]:
        rows = self.db.execute(
            "SELECT data_json FROM commutes WHERE building_key=? ORDER BY destination_id",
            (building_key,),
        ).fetchall()
        return [CommuteTime.model_validate_json(r["data_json"]) for r in rows]

    def listings_missing_commutes(self, destinations: Sequence[Destination]) -> list[Listing]:
        """Listings on the dashboard with no fresh commute for some saved destination."""
        if not destinations:
            return []
        out = []
        for listing in self.all_listings():
            for dest in destinations:
                if self.get_commute(listing.building_key, dest) is None:
                    out.append(listing)
                    break
        return out

    # ---------- enriched ----------

    def save_enriched(self, enriched: EnrichedListing) -> None:
        self.save_listing(enriched.listing)
        self._write(
            "INSERT OR REPLACE INTO enriched (listing_id, run_id, data_json, updated_at)"
            " VALUES (?,?,?,?)",
            (
                enriched.listing.listing_id,
                enriched.run_id,
                enriched.model_dump_json(),
                _iso(now_nyc()),
            ),
        )

    def get_enriched(self, listing_id: str) -> EnrichedListing | None:
        row = self.db.execute(
            "SELECT data_json FROM enriched WHERE listing_id=?", (listing_id,)
        ).fetchone()
        return EnrichedListing.model_validate_json(row["data_json"]) if row else None

    def all_enriched(self) -> list[EnrichedListing]:
        rows = self.db.execute(
            "SELECT data_json FROM enriched ORDER BY updated_at DESC"
        ).fetchall()
        return [EnrichedListing.model_validate_json(r["data_json"]) for r in rows]

    # ---------- geocode cache ----------

    def get_geocode(self, query: str) -> Location | None:
        row = self.db.execute(
            "SELECT data_json FROM geocode_cache WHERE query=?", (query,)
        ).fetchone()
        return Location.model_validate_json(row["data_json"]) if row else None

    def save_geocode(self, query: str, location: Location) -> None:
        self._write(
            "INSERT OR REPLACE INTO geocode_cache (query, data_json, created_at) VALUES (?,?,?)",
            (query, location.model_dump_json(), _iso(now_nyc())),
        )

    # ---------- neighborhood aliases ----------

    def get_neighborhood_alias(self, google_name: str) -> tuple[str | None, str | None] | None:
        """(westegg_name, confidence) for a Google neighborhood, or None if never asked."""
        row = self.db.execute(
            "SELECT westegg_name, confidence FROM neighborhood_aliases WHERE google_name=?",
            (google_name.strip().lower(),),
        ).fetchone()
        return (row["westegg_name"], row["confidence"]) if row else None

    def save_neighborhood_alias(
        self, google_name: str, westegg_name: str | None, confidence: str | None, source: str
    ) -> None:
        self._write(
            "INSERT OR REPLACE INTO neighborhood_aliases"
            " (google_name, westegg_name, confidence, source, created_at) VALUES (?,?,?,?,?)",
            (google_name.strip().lower(), westegg_name, confidence, source, _iso(now_nyc())),
        )

    def all_neighborhood_aliases(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM neighborhood_aliases ORDER BY google_name"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- llm calls ----------

    def record_llm_call(
        self,
        run_id: str | None,
        module: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        ok: bool,
        cost_usd: float,
    ) -> None:
        self._write(
            "INSERT INTO llm_calls (run_id, module, model, input_tokens, output_tokens,"
            " latency_ms, ok, cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                module,
                model,
                input_tokens,
                output_tokens,
                latency_ms,
                int(ok),
                cost_usd,
                _iso(now_nyc()),
            ),
        )

    def run_cost_usd(self, run_id: str) -> float | None:
        row = self.db.execute(
            "SELECT SUM(cost_usd) AS total FROM llm_calls WHERE run_id=?", (run_id,)
        ).fetchone()
        return row["total"]

    def llm_calls(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM llm_calls ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def runs(self, limit: int = 50) -> list[RunSummary]:
        rows = self.db.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            RunSummary(
                run_id=r["run_id"],
                status=r["status"],
                started_at=_dt(r["started_at"]),
                finished_at=_dt(r["finished_at"]),
                counts=json.loads(r["counts_json"] or "{}"),
                errors=json.loads(r["errors_json"] or "[]"),
            )
            for r in rows
        ]

    # ---------- jobs ----------

    def queue_job(self, name: str, params: dict[str, Any]) -> JobRun:
        job = JobRun(
            job_id=uuid.uuid4().hex[:12],
            name=name,
            params=params,
            status="queued",
            queued_at=now_nyc(),
        )
        self._write(
            "INSERT INTO jobs (job_id, name, params_json, status, queued_at, artifacts_json)"
            " VALUES (?,?,?,?,?,?)",
            (job.job_id, job.name, json.dumps(job.params), "queued", _iso(job.queued_at), "[]"),
        )
        return job

    def _job(self, row: sqlite3.Row) -> JobRun:
        return JobRun(
            job_id=row["job_id"],
            name=row["name"],
            params=json.loads(row["params_json"] or "{}"),
            status=row["status"],
            queued_at=_dt(row["queued_at"]),
            started_at=_dt(row["started_at"]),
            finished_at=_dt(row["finished_at"]),
            summary=row["summary"],
            artifacts=json.loads(row["artifacts_json"] or "[]"),
            error=row["error"],
        )

    def get_job(self, job_id: str) -> JobRun | None:
        row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._job(row) if row else None

    def jobs(self, limit: int = 50) -> list[JobRun]:
        rows = self.db.execute(
            "SELECT * FROM jobs ORDER BY queued_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._job(r) for r in rows]

    def claim_next_job(self) -> JobRun | None:
        """Take the oldest queued job and mark it running, atomically.

        The UPDATE ... WHERE status='queued' is the lock: two workers racing for the
        same job means one of them changes no rows and moves on.
        """
        row = self.db.execute(
            "SELECT job_id FROM jobs WHERE status='queued' ORDER BY queued_at LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        cur = self._write(
            "UPDATE jobs SET status='running', started_at=? WHERE job_id=? AND status='queued'",
            (_iso(now_nyc()), row["job_id"]),
        )
        if cur.rowcount == 0:
            return None
        return self.get_job(row["job_id"])

    def finish_job(
        self,
        job_id: str,
        status: str,
        summary: str | None = None,
        artifacts: Sequence[str] = (),
        error: str | None = None,
    ) -> None:
        self._write(
            "UPDATE jobs SET status=?, finished_at=?, summary=?, artifacts_json=?, error=?"
            " WHERE job_id=?",
            (status, _iso(now_nyc()), summary, json.dumps(list(artifacts)), error, job_id),
        )

    def request_cancel(self, job_id: str) -> None:
        """Ask a job to stop. A queued job is cancelled outright."""
        self._write("UPDATE jobs SET cancel_requested=1 WHERE job_id=?", (job_id,))
        self._write(
            "UPDATE jobs SET status='cancelled', finished_at=?"
            " WHERE job_id=? AND status='queued'",
            (_iso(now_nyc()), job_id),
        )

    def cancel_requested(self, job_id: str) -> bool:
        row = self.db.execute(
            "SELECT cancel_requested FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        return bool(row and row["cancel_requested"])

    def fail_orphaned_jobs(self) -> int:
        """Mark anything left `running` as failed. Called when a worker starts up."""
        cur = self._write(
            "UPDATE jobs SET status='failed', finished_at=?, error='worker restarted'"
            " WHERE status='running'",
            (_iso(now_nyc()),),
        )
        return cur.rowcount

    def log_job(self, job_id: str, level: str, message: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM job_logs WHERE job_id=?", (job_id,)
        ).fetchone()
        seq = int(row["next"])
        self._write(
            "INSERT INTO job_logs (job_id, seq, ts, level, message) VALUES (?,?,?,?,?)",
            (job_id, seq, _iso(now_nyc()), level, message),
        )
        return seq

    def job_log(self, job_id: str, after_seq: int = 0) -> list[JobLogLine]:
        rows = self.db.execute(
            "SELECT seq, ts, level, message FROM job_logs WHERE job_id=? AND seq>? ORDER BY seq",
            (job_id, after_seq),
        ).fetchall()
        return [
            JobLogLine(seq=r["seq"], ts=_dt(r["ts"]), level=r["level"], message=r["message"])
            for r in rows
        ]


def open_store(path: Path | str | None = None, readonly: bool = False) -> Store:
    """Open the configured database, or a specific file (tests, demo.db).

    A `mode=ro` connection cannot create the file, nor its -wal/-shm sidecars, and
    sqlite reports only "unable to open database file" when it is absent. So the schema
    is created first when the file does not exist — otherwise every read-only caller
    (api.py's reads, `rentsearch run` printing its summary) has to special-case a fresh
    install.
    """
    target = Path(path) if path else config.paths().db
    if readonly and not target.exists():
        Store(target).close()
    return Store(target, readonly=readonly)


def open_untouched(path: Path) -> sqlite3.Connection:
    """A connection that reads `path` without altering a byte of it or its -wal.

    Not mode=ro: a read-only connection cannot open a WAL database whose -shm is
    absent, as it is after a clean shutdown. But a plain connection that is the last to
    close checkpoints the -wal into the main file -- no row lost, yet the files change,
    on a machine that was only meant to be read. NO_CKPT_ON_CLOSE stops that.
    """
    db = sqlite3.connect(path)
    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    db.execute("PRAGMA busy_timeout = 10000")
    return db
