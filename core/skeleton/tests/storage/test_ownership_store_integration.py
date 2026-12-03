"""The ownership column of a versioned document on a real Postgres.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.clients import client_ctx
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.versioning.store import PostgresVersionedStore

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"


@pytest.fixture
async def token(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres ownership records are opt-in: set {_OPT_IN_ENV}=1 and the TAI_DATABASE_DEFAULT_PG_*"
        )
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    yield uuid.uuid4().hex[:12]
    await release_loop_bound_resources()


async def test_a_versioned_document_s_ownership_column_is_written_and_read_back(token: str) -> None:
    store = PostgresVersionedStore()
    kind = f"owned-{token}"
    ownership = {"owner": "alice", "visibility": "private", "shared_with": None, "enabled": True}
    try:
        created = await store.create(kind, "p", {"n": 1}, ownership=ownership)
        assert created.ownership == ownership
        assert (await store.get(kind, "p")).ownership == ownership
        shared = {**ownership, "visibility": "shared", "shared_with": "*"}
        await store.set_ownership(kind, "p", shared)
        assert [record.ownership for record in await store.list(kind)] == [shared]
        await store.save_version(kind, "p", {"n": 2})
        assert (await store.rollback(kind, "p", 1)).ownership == shared
        assert (await store.rename(kind, "p", "q")).ownership == shared
        with pytest.raises(DocumentNotFoundError):
            await store.set_ownership(kind, "absent", shared)
        await store.create(kind, "bare", {"n": 1})
        assert (await store.get(kind, "bare")).ownership is None
    finally:
        await store.delete(kind, "q")
        await store.delete(kind, "bare")
