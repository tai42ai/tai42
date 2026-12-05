"""Deployment settings a test turns on through the environment: the public base URL and the default database."""

from __future__ import annotations

import pytest

from tai42_skeleton.settings.public_base_url import public_base_url_settings

from ._real_pg_opt_in import real_pg_opted_in


def set_public_base_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """Set (or unset) ``TAI_PUBLIC_BASE_URL`` and drop its cached settings so the next read sees it."""
    if value is None:
        monkeypatch.delenv("TAI_PUBLIC_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("TAI_PUBLIC_BASE_URL", value)
    public_base_url_settings.cache_clear()


def turn_default_database_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model a configured deployment with the default database on, for a store whose Postgres the test fakes. Under
    the real-Postgres opt-in (``TAI42_SKELETON_REAL_PG``) this does nothing: the store connects to the operator's
    ``TAI_DATABASE_DEFAULT_PG_*``, which a fake password would break."""
    if real_pg_opted_in():
        return
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
