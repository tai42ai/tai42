"""The media retention settings: defaults and env overrides."""

from __future__ import annotations

import pytest

from tai42_skeleton.settings.media_ingest import media_retention_settings


def test_media_retention_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEDIA_INGEST_PENDING_TTL_SECONDS", raising=False)
    media_retention_settings.cache_clear()
    settings = media_retention_settings()
    assert settings.pending_ttl_seconds == 900
    assert settings.reaper_interval_seconds == 300

    monkeypatch.setenv("MEDIA_INGEST_PENDING_TTL_SECONDS", "60")
    media_retention_settings.cache_clear()
    assert media_retention_settings().pending_ttl_seconds == 60
