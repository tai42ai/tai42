"""Shared fixtures of the sessions operation's tests: a fake versioned store and an empty kind registry."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests._fakes.postgres_client import fake_postgres_client_ctx

import tai42_skeleton.versioning.store as store_module
from tai42_skeleton.sessions.kind_registry import abort_staging, reset_kind_registry

from ...versioning.conftest import FakeVersioningPg


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningPg:
    fake = FakeVersioningPg()

    monkeypatch.setattr(store_module, "client_ctx", fake_postgres_client_ctx(fake))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    return fake


@pytest.fixture(autouse=True)
def _empty_kind_registry() -> Iterator[None]:
    abort_staging()
    reset_kind_registry()
    yield
    abort_staging()
    reset_kind_registry()
