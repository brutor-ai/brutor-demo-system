"""FRAUD_VERDICT_TTL_SECONDS: how long a screening verdict stays good."""

from datetime import UTC, datetime, timedelta

import pytest

from fraud_screener.config import Settings

AS_OF = datetime(2026, 11, 24, 10, 0, 0, tzinfo=UTC)


def test_default_is_ten_minutes(monkeypatch):
    monkeypatch.delenv("FRAUD_VERDICT_TTL_SECONDS", raising=False)
    settings = Settings.from_env()
    assert settings.verdict_ttl_seconds == 600
    assert settings.expires_at(AS_OF) == AS_OF + timedelta(minutes=10)


def test_the_stale_scene_runs_with_five_seconds(monkeypatch):
    monkeypatch.setenv("FRAUD_VERDICT_TTL_SECONDS", "5")
    assert Settings.from_env().expires_at(AS_OF) == AS_OF + timedelta(seconds=5)


@pytest.mark.parametrize("value", ["0", "-3", "ten", "1.5"])
def test_a_bad_value_is_refused_by_name(monkeypatch, value):
    monkeypatch.setenv("FRAUD_VERDICT_TTL_SECONDS", value)
    with pytest.raises(ValueError, match="FRAUD_VERDICT_TTL_SECONDS"):
        Settings.from_env()
