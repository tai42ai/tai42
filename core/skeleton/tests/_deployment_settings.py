"""Deployment settings a test sets: the public base URL and the default database it turns on through the environment,
and the deployment a unit test starts as, with no database configured and no env file read, whatever the host names."""

from __future__ import annotations

import os
from typing import Final

import pytest
from tai42_kit.settings import DEFAULT_ENV_FILE, TaiBaseSettings

from tai42_skeleton.settings.public_base_url import public_base_url_settings

from ._env_gated_tiers import real_pg_given

_DATABASE_ENV_PREFIXES: Final = ("TAI_DATABASE_", "TAI_DB_BINDING_")


def set_public_base_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """Set (or unset) ``TAI_PUBLIC_BASE_URL`` and drop its cached settings so the next read sees it."""
    if value is None:
        monkeypatch.delenv("TAI_PUBLIC_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("TAI_PUBLIC_BASE_URL", value)
    public_base_url_settings.cache_clear()


def turn_default_database_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model a configured deployment with the default database on, for a store whose Postgres the test fakes. Under
    the live Postgres ``TAI42_SKELETON_REAL_PG`` gives this does nothing: the store connects to the operator's
    ``TAI_DATABASE_DEFAULT_PG_*``, which a fake password would break."""
    if real_pg_given():
        return
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")


def deploy_with_no_database_and_no_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test reads neither the host's database variables nor the working directory's env file, in any context
    or thread."""
    for name in [name for name in os.environ if name.startswith(_DATABASE_ENV_PREFIXES)]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(TaiBaseSettings, "tai_env_file", None)


def turn_env_file_reading_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the working directory's env file, for a test of env-file reading."""
    monkeypatch.setattr(TaiBaseSettings, "tai_env_file", DEFAULT_ENV_FILE)
