"""Use keeps a connection alive on the REAL token store: a used record about to lapse is still listed after
one more use.

Like its ``*_integration.py`` siblings it needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``, the
``TAI_DATABASE_DEFAULT_PG_*`` env and ``CONNECTOR_STORE_REDIS_URL``; selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from .._env_gated_tiers import require_real_pg, require_real_redis
from .._platform_chains import apply_platform_chains
from .conftest import install, make_oauth_descriptor

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store() -> AsyncIterator[tuple[RedisPgConnectorTokenStore, str, str]]:
    require_real_pg("the session-expiry filter")
    require_real_redis("the connection cache", env="CONNECTOR_STORE_REDIS_URL")
    reset_all_settings()
    refresh_owner.reset()
    await apply_platform_chains()
    store = RedisPgConnectorTokenStore()
    connector_id = f"kalive{uuid.uuid4().hex[:10]}"
    cid = str(uuid.uuid4())
    yield store, connector_id, cid
    await store.delete(cid)


async def _seed(
    store: RedisPgConnectorTokenStore, connector_id: str, cid: str, *, session_expires_at: datetime
) -> bytes:
    now = datetime.now(UTC)
    record = ConnectionRecord(
        connection_id=cid,
        connector_id=connector_id,
        connector_display_name="Acme",
        kind="oauth",
        way="signin",
        owner=DEPLOYMENT_PRINCIPAL,
        account_identity="a@example.com",
        enabled_sub_services=["mail"],
        access_token=SecretStr("long-lived-at"),
        access_token_expires_at=None,
        state="connected",
        single=True,
        created_at=now,
        credential_written_at=now,
    )
    connection = dataclasses.replace(sealed_connection(record), session_expires_at=session_expires_at)
    await store.put(connection, create_only=True)
    return connection.blob


async def test_a_used_record_about_to_lapse_is_still_listed_after_one_more_use(real_store, monkeypatch) -> None:
    store, connector_id, cid = real_store
    install(make_oauth_descriptor(connector_id=connector_id))
    blob = await _seed(store, connector_id, cid, session_expires_at=datetime.now(UTC) + timedelta(seconds=2))
    auth = await refresh_mod.serve_record(cid)
    assert auth is not None
    await asyncio.sleep(2.5)
    assert cid in [row.facts.connection_id for row in await store.live_connections()]
    # The stored ciphertext is byte-identical: only the session expiry moved.
    stored = await store.get(cid)
    assert stored is not None
    assert stored.blob == blob
