"""Deployment settings a test turns on through the environment: the public base URL and the default database, which a
unit test starts without whatever the host names."""

from __future__ import annotations

import os
from contextlib import ExitStack
from typing import Final

import pytest
from tai42_kit.settings import DEFAULT_ENV_FILE, env_file_reads_suspended

from tai42_skeleton.settings.public_base_url import public_base_url_settings

from ._env_gated_tiers import real_pg_given

_DATABASE_ENV_PREFIXES: Final = ("TAI_DATABASE_", "TAI_DB_BINDING_")

# Holds the host's env file unread for the life of the process.
_HOST_ENV_FILE_UNREAD = ExitStack()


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


def keep_host_database_out_of_unit_tests() -> None:
    """Start every unit test with no database configured, whatever the host names: every ``TAI_DATABASE_*`` and
    ``TAI_DB_BINDING_*`` variable leaves the process environment, and the working directory's env file, the host's, is
    read by no settings construction (a thread that does not copy the context still reads it). Under the live Postgres
    ``TAI42_SKELETON_REAL_PG`` gives this does nothing: the ``integration`` tier keeps the operator's database."""
    if real_pg_given():
        return
    for name in [name for name in os.environ if name.startswith(_DATABASE_ENV_PREFIXES)]:
        del os.environ[name]
    _HOST_ENV_FILE_UNREAD.enter_context(env_file_reads_suspended(DEFAULT_ENV_FILE))
