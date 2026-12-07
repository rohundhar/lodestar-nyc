"""config.yaml and .env access."""

from __future__ import annotations

import pytest

from rentsearch import config


@pytest.fixture
def cfg() -> config.Config:
    return config.load_config()


def test_the_real_config_yaml_validates(cfg: config.Config):
    assert set(cfg.alerts.known_sources) == {"streeteasy", "zillow", "apartments_com"}
    assert cfg.alerts.label == "RentSearch"
    assert cfg.models.parser == "claude-haiku-5-5"
    assert cfg.models.environment_agent == "claude-sonnet-5-5"
    assert cfg.scan.max_listings_per_run == 60
    assert cfg.cache_ttl_days.building == 30
    assert cfg.cache_ttl_days.environment == 180
    assert cfg.commute.depart_hour_minute == (8, 30)


@pytest.mark.parametrize(
    "domain,expected",
    [
        ("zillow.com", "zillow"),
        ("mail.zillow.com", "zillow"),          # a known subdomain still matches
        ("streeteasy.com", "streeteasy"),
        ("apartments.com", "apartments_com"),
        ("notzillow.com", None),                # a suffix that is not a subdomain
        ("corcoran.com", None),
    ],
)
def test_source_for_domain(cfg: config.Config, domain: str, expected: str | None):
    got = cfg.source_for_domain(domain)
    assert (got[0] if got else None) == expected


@pytest.mark.parametrize(
    "category,minutes,expected",
    [
        ("default", 5, "near"),
        ("default", 6, "ok"),
        ("default", 12, "ok"),
        ("default", 13, "far"),
        ("grocery", 8, "near"),
        ("grocery", 16, "far"),
        ("library", 20, "ok"),
        ("commute", 30, "near"),
        ("commute", 46, "far"),
        ("coffee", 5, "near"),      # unlisted category falls back to default
        ("default", None, None),
    ],
)
def test_badge_thresholds(cfg: config.Config, category, minutes, expected):
    assert cfg.badge(category, minutes) == expected


def test_paths_resolve_under_the_repo_root():
    paths = config.paths()
    assert paths.config_file.exists()
    assert paths.static == paths.data / "static"
    assert paths.db.is_absolute()


def test_missing_lists_only_the_required_secrets():
    secrets = config.Secrets(anthropic_api_key="k")
    missing = secrets.missing()
    assert "ANTHROPIC_API_KEY" not in missing
    assert "GMAIL_ADDRESS" in missing
    assert "NYC_OPENDATA_APP_TOKEN" not in missing, "optional: only raises rate limits"
    assert config.Secrets(
        gmail_address="a", gmail_app_password="b", anthropic_api_key="c", google_maps_api_key="d"
    ).missing() == []
