"""A REAL Postgres + Redis exercise of the connection store: every fact kept in its column, the three partial
unique indexes read off the driver's real violation, the compare-and-set on the real ``BYTEA`` blob, the lapsed
session's filter over a live ``timestamptz``, the ending and the restore as the database runs them, and the
version-fenced cache beside them — behavior no in-memory table can prove.

The durable Postgres is the operator-provided ``TAI_DATABASE_DEFAULT_PG_*``; the redis cache is the shared
instance named by ``CONNECTOR_STORE_REDIS_URL``. It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``.
Selected without them, the tests fail."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import LiteralString

import pytest
from psycopg import Rollback
from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionGrant
from tai42_contract.connectors.store import (
    ConnectionAccountTakenError,
    ConnectionSlotTakenError,
    SlotHolder,
    StoredConnection,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_settings
from tai42_kit.time_testing import poll_until
from tests._store_sql import advisory_lock_waiters, execute_store_sql, fetch_store_value

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.redis_pg import RestoreRowResult
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.ownership.record_lock import lock_owned_records
from tai42_skeleton.utils.redis_typing import awaited

from .token_store_run import TokenStoreRun, real_token_store_run

pytestmark = pytest.mark.integration

PAST = datetime.now(UTC) - timedelta(hours=1)
FUTURE = datetime.now(UTC) + timedelta(hours=1)


@pytest.fixture
async def run() -> AsyncIterator[TokenStoreRun]:
    async with real_token_store_run("conn_it", needs="the durable UNIQUE constraint + CAS + a real cache") as run:
        yield run


async def _entry(run: TokenStoreRun, connection_id: str) -> dict[bytes, bytes]:
    async with client_ctx(RedisClient, connector_store_settings().redis) as client:
        return await awaited(client.hgetall(run.store._cache.key(connection_id)))


async def _version(connection_id: str) -> int:
    version = await fetch_store_value(
        "SELECT cache_version FROM connector_connections WHERE connection_id = %s", (connection_id,)
    )
    assert isinstance(version, int)
    return version


async def test_every_fact_is_kept_in_its_column(run: TokenStoreRun) -> None:
    whole = run.connection(
        b"sealed",
        session_expires_at=FUTURE,
        visibility="shared",
        account_identity="acc-1",
        details={"email": "alice@acme.test"},
        settings={"max_items": 5, "group": {"names": ["a", "b"]}},
        enabled_sub_services=["mail", "cal"],
        granted_scopes=["mail.read"],
        scopes_wanted=["mail.send"],
        access_token_expires_at=FUTURE,
        grant=ConnectionGrant(issuer="https://id.acme.test", resource="https://acme.test", client_id="c-1"),
        state="error",
        state_text="the service answered 500",
        vendor_revocation="failed",
        transferred_by="user:bob",
        transferred_at=PAST,
    )
    bare = run.connection(b"sealed", single=None)
    for connection in (whole, bare):
        await run.store.put(connection, create_only=True)
        connection_id = connection.facts.connection_id
        assert await run.store.get(connection_id, durable=True) == connection
        assert await run.store.get(connection_id) == connection


async def test_the_standing_connections_of_a_connector_are_counted_by_owner(run: TokenStoreRun) -> None:
    first = run.connection(b"one", single=None, owner="user:alice")
    connector_id = first.facts.connector_id
    for connection in (
        first,
        run.connection(b"two", single=None, owner="user:alice"),
        run.connection(b"three", single=None, owner="user:bob"),
        run.connection(b"revoked", single=None, owner="user:bob", state="revoked"),
        run.connection(b"lapsed", single=None, owner="user:carol", session_expires_at=PAST),
    ):
        await run.store.put(connection, create_only=True)
    assert await run.store.standing_counts([connector_id, "absent"]) == {connector_id: {"user:alice": 2, "user:bob": 1}}


async def test_a_held_slot_refuses_every_write_that_claims_it(run: TokenStoreRun) -> None:
    s = run.store
    await s.put(run.connection(b"first"), create_only=True)
    second = run.connection(b"second")
    with pytest.raises(ConnectionSlotTakenError):
        await s.put(second, create_only=True)
    shared = replace(second, facts=second.facts.model_copy(update={"visibility": "shared", "shared_with": "*"}))
    await s.put(shared)
    with pytest.raises(ConnectionSlotTakenError):
        await s.put(second, expected_blob=b"second")
    with pytest.raises(ConnectionSlotTakenError):
        await s.put(run.connection(b"third", owner="user:carol", visibility="shared"))
    # A record beside the slot, and one of a connector that has none, are never arbitrated.
    await s.put(run.connection(b"beside", single=False))
    await s.put(run.connection(b"many", single=None))


async def test_an_account_is_held_by_one_connection_not_revoked(run: TokenStoreRun) -> None:
    s = run.store
    lapsed = run.connection(b"lapsed", single=None, account_identity="acc-1", session_expires_at=PAST)
    live = run.connection(b"live", single=None, account_identity="acc-1", owner="user:bob")
    await s.put(lapsed, create_only=True)
    assert await s.account_connection(run.token, "acc-1") is None
    await s.put(live, create_only=True)
    assert await s.get(lapsed.facts.connection_id, include_expired=True) is None
    assert await s.account_connection(run.token, "acc-1") == live
    with pytest.raises(ConnectionAccountTakenError):
        await s.put(run.connection(b"again", single=None, account_identity="acc-1"), create_only=True)
    await s.end_connections(run.token, state_text="Acme was changed", session_expires_at=FUTURE)
    await s.put(run.connection(b"again", single=None, account_identity="acc-1"), create_only=True)


async def test_the_reads_of_many_hide_a_lapsed_session(run: TokenStoreRun) -> None:
    s = run.store
    own = run.connection(b"own", session_expires_at=FUTURE)
    shared = run.connection(b"shared", owner="user:bob", visibility="shared")
    others = run.connection(b"others", owner="user:carol")
    lapsed = run.connection(b"lapsed", single=False, session_expires_at=PAST)
    for connection in (own, shared, others, lapsed):
        await s.put(connection, create_only=True)

    def ordered(*connections: StoredConnection) -> list[StoredConnection]:
        return sorted(connections, key=lambda one: one.facts.connection_id)

    assert await s.usable_connections(run.token, "user:alice") == ordered(own, shared)
    assert await s.usable_connections(run.token, "user:dave") == [shared]
    assert await s.live_connections(run.token) == ordered(own, shared, others)
    assert lapsed not in await s.live_connections()
    assert lapsed in await s.list_all_including_expired()
    assert await s.get(lapsed.facts.connection_id) is None
    assert await s.get(lapsed.facts.connection_id, include_expired=True) == lapsed


async def test_a_second_create_under_one_id_is_refused(run: TokenStoreRun) -> None:
    first = run.connection(b"first")
    await run.store.put(first, create_only=True)
    with pytest.raises(ConnectorError, match="already exists"):
        await run.store.put(replace(first, blob=b"second"), create_only=True)
    assert await run.store.get(first.facts.connection_id) == first


async def test_a_compare_and_set_commits_on_the_stored_blob_alone(run: TokenStoreRun) -> None:
    s = run.store
    first = run.connection(b"v1")
    connection_id = first.facts.connection_id
    await s.put(first, create_only=True)
    created = await _version(connection_id)
    assert await s.put(replace(first, blob=b"v2"), expected_blob=b"v1") is True
    assert await s.put(replace(first, blob=b"v3"), expected_blob=b"v1") is False
    assert await s.get(connection_id) == replace(first, blob=b"v2")
    assert await _version(connection_id) > created


async def test_the_blob_alone_is_rewritten(run: TokenStoreRun) -> None:
    s = run.store
    first = run.connection(b"v1", session_expires_at=FUTURE)
    connection_id = first.facts.connection_id
    await s.put(first, create_only=True)
    moved_on = FUTURE + timedelta(days=30)
    assert await s.put(replace(first, session_expires_at=moved_on), expected_blob=b"v1") is True
    assert await s.rewrite_blob(first, b"v2") is True
    assert await s.rewrite_blob(first, b"v3") is False
    for durable in (False, True):
        assert await s.get(connection_id, durable=durable) == replace(first, blob=b"v2", session_expires_at=moved_on)


async def test_a_slots_lapsed_holder_is_named_and_deleted(run: TokenStoreRun) -> None:
    s = run.store
    lapsed = run.connection(b"lapsed", session_expires_at=PAST)
    live = run.connection(b"live", owner="user:bob", session_expires_at=FUTURE)
    await s.put(lapsed, create_only=True)
    await s.put(live, create_only=True)
    lapsed_id, live_id, claimant = lapsed.facts.connection_id, live.facts.connection_id, run.cid()
    assert await s.slot_holder(run.slot()) == SlotHolder(connection_id=lapsed_id, lapsed=True)
    assert await s.slot_holder(run.slot("user:bob")) == SlotHolder(connection_id=live_id, lapsed=False)
    assert await s.slot_holder(run.slot(shared=True)) is None

    assert await s.delete_lapsed_slot_holder(run.slot("user:bob"), claimant=claimant) is None
    assert await s.delete_lapsed_slot_holder(run.slot(), claimant=lapsed_id) is None
    assert await s.delete_lapsed_slot_holder(run.slot(), claimant=claimant) == lapsed
    assert await s.slot_holder(run.slot()) is None


async def test_a_cache_miss_is_filled_from_the_database(run: TokenStoreRun) -> None:
    connection = run.connection(b"warm")
    connection_id = connection.facts.connection_id
    await run.store.put(connection, create_only=True)
    await run.store._cache.drop(connection_id)
    assert await run.store.get(connection_id) == connection
    entry = await _entry(run, connection_id)
    assert (entry[b"blob"], int(entry[b"ver"])) == (b"warm", await _version(connection_id))


async def test_a_deleted_connection_is_served_by_nothing(run: TokenStoreRun) -> None:
    connection = run.connection(b"sealed")
    await run.store.put(connection, create_only=True)
    await run.store.delete(connection.facts.connection_id)
    assert await run.store.get(connection.facts.connection_id) is None
    assert await run.store.live_connections(run.token) == []


async def test_an_ending_answers_each_connection_as_it_stood(run: TokenStoreRun) -> None:
    s = run.store
    held = run.connection(b"held", access_token_expires_at=FUTURE)
    lapsed = run.connection(b"lapsed", single=None, state="error", state_text="refused", session_expires_at=PAST)
    over = run.connection(b"over", single=False, state="revoked", state_text="kept")
    for connection in (held, lapsed, over):
        await s.put(connection, create_only=True)

    ended = await s.end_connections(run.token, state_text="Acme was changed", session_expires_at=FUTURE)

    assert [one.was for one in ended] == sorted((held, lapsed), key=lambda one: one.facts.connection_id)
    for was in (held, lapsed):
        now = await s.get(was.facts.connection_id)
        assert now is not None
        assert (now.blob, now.session_expires_at) == (b"", FUTURE)
        assert (now.facts.state, now.facts.state_text) == ("revoked", "Acme was changed")
        assert now.facts.access_token_expires_at is None
        assert not now.facts.single
    assert await s.get(over.facts.connection_id) == over
    # The slot is free again.
    await s.put(run.connection(b"next"), create_only=True)


async def test_an_ending_that_does_not_commit_ends_nothing(run: TokenStoreRun) -> None:
    connection = run.connection(b"held")
    await run.store.put(connection, create_only=True)
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        await run.store.end_connections_on(conn, run.token, state_text="gone", session_expires_at=FUTURE)
        raise Rollback
    assert await run.store.get(connection.facts.connection_id, durable=True) == connection


async def _a_lock_is_waited_for() -> bool:
    return await advisory_lock_waiters() > 0


async def test_a_restore_waits_for_the_act_that_holds_a_connection(run: TokenStoreRun) -> None:
    connection = run.connection(b"mine")
    connection_id = connection.facts.connection_id
    await run.store.put(connection, create_only=True)
    restored = replace(connection, blob=b"restored")
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        await lock_owned_records(conn, CONNECTION_KIND.key, [connection_id])
        restoring = asyncio.create_task(run.store.restore([restored], overwrite=False))
        await poll_until(_a_lock_is_waited_for)
        await conn.execute("DELETE FROM connector_connections WHERE connection_id = %s", (connection_id,))
    # The act ended first, so the restore decides on what it left.
    assert await restoring == [RestoreRowResult(connection_id, "created")]
    assert await run.store.get(connection_id, durable=True) == restored


@pytest.mark.parametrize(
    "put_back",
    [
        "DELETE FROM connector_connections WHERE connection_id = %s",
        "UPDATE connector_connections SET cache_version = 1 WHERE connection_id = %s",
    ],
    ids=["new", "older"],
)
async def test_a_restore_into_another_database_is_served_past_the_cache_kept(
    run: TokenStoreRun, put_back: LiteralString
) -> None:
    s = run.store
    connection = run.connection(b"before")
    connection_id = connection.facts.connection_id
    await s.put(connection, create_only=True)
    for blob in (b"1", b"2", b"3"):
        await s.put(replace(connection, blob=blob))
    await execute_store_sql(put_back, (connection_id,))

    await s.restore([replace(connection, blob=b"restored")], overwrite=True)
    assert await s.get(connection_id) == replace(connection, blob=b"restored")
    assert await s.put(replace(connection, blob=b"refreshed"), expected_blob=b"restored") is True
    assert await s.get(connection_id) == replace(connection, blob=b"refreshed")
    assert await _version(connection_id) <= time.time() * 1_000_000 + 5_000_000
