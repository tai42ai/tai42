"""Shared fixtures of the sessions operation's tests: a fake versioned store and an empty kind registry."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from tai42_kit.clients.impl.postgres import PostgresClient

import tai42_skeleton.versioning.store as store_module
from tai42_skeleton.operations.sessions.kind_registry import abort_staging, reset_kind_registry

from ...versioning.conftest import FakeVersioningPg


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningPg:
    fake = FakeVersioningPg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):  # type: ignore[no-untyped-def]
        if client_cls is not PostgresClient:
            raise AssertionError(f"unexpected client_cls in fake: {client_cls!r}")
        yield fake

    monkeypatch.setattr(store_module, "client_ctx", fake_client_ctx)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    return fake


@pytest.fixture(autouse=True)
def _empty_kind_registry() -> Iterator[None]:
    abort_staging()
    reset_kind_registry()
    yield
    abort_staging()
    reset_kind_registry()
