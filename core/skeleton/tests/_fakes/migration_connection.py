"""A stand-in for the pinned connection the migration runner applies chains on, for tests with no live Postgres."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import pytest
from tai42_kit.clients import PostgresConnectionSettings
from tai42_kit.db import migrations as kit_migrations


class _Cursor:
    """A result with no row: every chain's history is empty."""

    async def execute(self, query: str, params: object = None) -> None:
        return None

    async def fetchall(self) -> list[Any]:
        return []


class _Connection:
    def __init__(self, refused_script: str | None, reason: psycopg.Error | None) -> None:
        self._refused_script = refused_script
        self._reason = reason

    async def set_autocommit(self, value: bool) -> None:
        return None

    async def execute(self, query: str, params: object = None) -> None:
        if self._reason is not None and query == self._refused_script:
            raise self._reason

    @asynccontextmanager
    async def cursor(self, *, row_factory: object) -> AsyncIterator[_Cursor]:
        yield _Cursor()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield


def install_migration_connections(
    monkeypatch: pytest.MonkeyPatch,
    *,
    down: Mapping[str, psycopg.OperationalError] | None = None,
    refused_script: str | None = None,
    reason: psycopg.Error | None = None,
) -> list[str]:
    """Run the migration runner on databases with an empty history; return the hosts it connected to, in order.

    A host in ``down`` refuses the connect with its error. A script whose text is ``refused_script`` is refused with
    ``reason``.
    """
    connected: list[str] = []

    @asynccontextmanager
    async def _pinned(settings: PostgresConnectionSettings) -> AsyncIterator[_Connection]:
        host = str(settings.pg_host)
        if down is not None and host in down:
            raise down[host]
        connected.append(host)
        yield _Connection(refused_script, reason)

    monkeypatch.setattr(kit_migrations, "pinned_connection", _pinned)
    return connected
