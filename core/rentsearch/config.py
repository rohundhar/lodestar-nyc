"""Typed access to config.yaml, .env and the project's paths.

Thresholds and model choices live in config.yaml; secrets live in .env and are never
committed. Both are read once and cached.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


def repo_root() -> Path:
    """The workspace root — the directory holding config.yaml."""
    override = os.environ.get("RENTSEARCH_ROOT")
    if override:
        return Path(override).resolve()
    return Path(__file__).resolve().parents[2]


class Paths(BaseModel):
    root: Path
    config_file: Path
    data: Path
    static: Path
    jobs: Path
    db: Path

    @property
    def demo_db(self) -> Path:
        return self.data / "demo.db"


@functools.cache
def paths() -> Paths:
    root = repo_root()
    load_dotenv(root / ".env")
    data = root / "data"
    db = os.environ.get("RENTSEARCH_DB", "data/rentsearch.db")
    db_path = Path(db)
    if not db_path.is_absolute():
        db_path = root / db_path
    return Paths(
        root=root,
        config_file=root / "config.yaml",
        data=data,
        static=data / "static",
        jobs=data / "jobs",
        db=db_path,
    )


# ---------- config.yaml ----------


class KnownSource(BaseModel):
    label: str
    domains: list[str]


class AlertsConfig(BaseModel):
    lookback_days: int = 3
    known_sources: dict[str, KnownSource] = {}
    label: str = "RentSearch"


class CommuteConfig(BaseModel):
    max_destinations: int = 3
    depart_local_time: str = "08:30"

    @property
    def depart_hour_minute(self) -> tuple[int, int]:
        hour, minute = self.depart_local_time.split(":")
        return int(hour), int(minute)


class ModelsConfig(BaseModel):
    parser: str
    environment_agent: str
    neighborhood_match: str
    report: str
    # Only called when the heatmap page changes shape; see setup/westegg_repair.py.
    recipe_repair: str = "claude-sonnet-5-5"


class ScanConfig(BaseModel):
    listing_concurrency: int = 4
    places_per_category: int = 3
    start_radius_m: int = 800
    max_radius_m: int = 4000
    violations_window_years: int = 5
    near_flood_m: int = 200
    max_listings_per_run: int = 60


class AdminConfig(BaseModel):
    job_poll_seconds: int = 2
    keep_static_backups: int = 5


class CacheTTL(BaseModel):
    building: int = 30
    environment: int = 180
    commute: int = 90


Badge = Literal["near", "ok", "far"]


class Config(BaseModel):
    alerts: AlertsConfig = AlertsConfig()
    commute: CommuteConfig = CommuteConfig()
    models: ModelsConfig
    scan: ScanConfig = ScanConfig()
    cache_ttl_days: CacheTTL = CacheTTL()
    admin: AdminConfig = AdminConfig()
    badges: dict[str, tuple[int, int]] = Field(default_factory=dict)

    def badge(self, category: str, minutes: int | None) -> Badge | None:
        """near <= a, ok <= b, else far. Unknown categories use `default`."""
        if minutes is None:
            return None
        near, ok = self.badges.get(category, self.badges.get("default", (5, 12)))
        if minutes <= near:
            return "near"
        if minutes <= ok:
            return "ok"
        return "far"

    def source_for_domain(self, domain: str) -> tuple[str, KnownSource] | None:
        """The known_sources entry whose domain the sender's domain ends with."""
        domain = domain.lower().lstrip(".")
        for key, entry in self.alerts.known_sources.items():
            for known in entry.domains:
                known = known.lower()
                if domain == known or domain.endswith("." + known):
                    return key, entry
        return None


@functools.cache
def load_config() -> Config:
    raw = yaml.safe_load(paths().config_file.read_text()) or {}
    return Config.model_validate(raw)


# ---------- .env ----------


class Secrets(BaseModel):
    gmail_address: str | None = None
    gmail_app_password: str | None = None
    anthropic_api_key: str | None = None
    google_maps_api_key: str | None = None
    nyc_opendata_app_token: str | None = None
    admin_passcode: str | None = None

    def missing(self) -> list[str]:
        """Names of the secrets a full pipeline run needs but does not have.

        NYC_OPENDATA_APP_TOKEN is optional (it only raises Socrata rate limits).
        """
        required = {
            "GMAIL_ADDRESS": self.gmail_address,
            "GMAIL_APP_PASSWORD": self.gmail_app_password,
            "ANTHROPIC_API_KEY": self.anthropic_api_key,
            "GOOGLE_MAPS_API_KEY": self.google_maps_api_key,
        }
        return [name for name, value in required.items() if not value]


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def load_secrets() -> Secrets:
    """Read .env every call, so `doctor` sees a key added mid-session."""
    paths()  # ensures load_dotenv has run
    load_dotenv(repo_root() / ".env", override=False)
    return Secrets(
        gmail_address=_env("GMAIL_ADDRESS"),
        gmail_app_password=_env("GMAIL_APP_PASSWORD"),
        anthropic_api_key=_env("ANTHROPIC_API_KEY"),
        google_maps_api_key=_env("GOOGLE_MAPS_API_KEY"),
        nyc_opendata_app_token=_env("NYC_OPENDATA_APP_TOKEN"),
        admin_passcode=_env("ADMIN_PASSCODE"),
    )
