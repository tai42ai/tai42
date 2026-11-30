"""A REAL Postgres + Redis round-trip of the connector backup sections: the encrypted
connection records restored under their original UUID ids with the ciphertext ``BYTEA``
carried verbatim, the per-row savepoint that isolates a held slot (the partial unique index of a ``one``
connector's private connection) to a single reported error while the rest still land, and the category
import's create/skip counts — behavior the fake pool cannot exhibit (the real constraint,
the real bytea, the real savepoint).

The SQL round-trip is pinned without a live store in ``test_store_backup.py``; only a real
database exercises the constraint + savepoint. It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1``
and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres (plus a live
``CONNECTOR_STORE_REDIS_URL`` for the cache invalidation). Without the opt-in it SKIPS
VISIBLY (never a silent skip)."""

from __future__ import annotations

import base64
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, LiteralString

import pytest
from tai42_contract.connectors.store import ConnectionSlot
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.backup import (
    export_connector_connections,
    import_connector_categories,
    import_connector_connections,
)
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.db import SKELETON_COMPONENT, skeleton_entry

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"


async def _pg_exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


@dataclass
class _Fixture:
    store: RedisPgConnectorTokenStore
    token: str
    cids: list[str] = field(default_factory=list)

    def cid(self) -> str:
        value = str(uuid.uuid4())
        self.cids.append(value)
        return value


@pytest.fixture
async def fix() -> AsyncIterator[_Fixture]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres connector backup round-trip is opt-in: set {_OPT_IN_ENV}=1, point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres and CONNECTOR_STORE_REDIS_URL at a live "
            "Redis to run it (needs the UNIQUE constraint + per-row savepoint + real bytea — no fake)"
        )
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    fixture = _Fixture(store=RedisPgConnectorTokenStore(), token=f"prov-it-{uuid.uuid4().hex[:12]}")
    await _wipe(fixture)
    yield fixture
    await _wipe(fixture)
    await release_loop_bound_resources()


async def _wipe(fixture: _Fixture) -> None:
    await _pg_exec("DELETE FROM connector_connections WHERE connector_id = %s", (fixture.token,))
    await _pg_exec("DELETE FROM connector_category WHERE id LIKE %s", (f"cat-{fixture.token}%",))
    if fixture.cids:
        async with client_ctx(RedisClient, connector_store_settings().redis) as client:
            for cid in fixture.cids:
                await client.delete(fixture.store._rec_key(cid))


def _slot(token: str, owner: str) -> ConnectionSlot:
    return ConnectionSlot(connector_id=token, owner=owner, visibility="private", single=True)


async def test_connection_records_round_trip_verbatim(fix: _Fixture) -> None:
    s, token = fix.store, fix.token
    first, second = fix.cid(), fix.cid()
    await s.put(first, b"cipher-1", create_only=True, slot=_slot(token, "user:alice"))
    await s.put(second, b"cipher-2", create_only=True, slot=_slot(token, "user:bob"))

    exported = [e for e in await export_connector_connections() if e["connector_id"] == token]
    assert len(exported) == 2
    # The ciphertext is carried base64 AS-IS — never decrypted, so the KEK boundary is never
    # crossed by the round-trip.
    assert {base64.b64decode(e["encrypted_blob_b64"]) for e in exported} == {b"cipher-1", b"cipher-2"}

    await _pg_exec("DELETE FROM connector_connections WHERE connector_id = %s", (token,))
    report = await import_connector_connections(exported)
    assert report.errors == []
    assert report.created == 2
    # The durable rows are back under their original UUID ids with the exact ciphertext.
    assert await s.get(first) == b"cipher-1"
    assert await s.get(second) == b"cipher-2"


def _entry(connection_id: str, token: str, blob: bytes) -> dict[str, Any]:
    return {
        "connection_id": connection_id,
        "connector_id": token,
        "owner": "user:alice",
        "visibility": "private",
        "single": True,
        "session_expires_at": None,
        "encrypted_blob_b64": base64.b64encode(blob).decode("ascii"),
    }


async def test_a_held_slot_is_isolated_to_one_reported_error(fix: _Fixture) -> None:
    s, token = fix.store, fix.token
    good, clash = fix.cid(), fix.cid()
    # A DIFFERENT connection claiming the same private slot of a ``one`` connector: the real partial
    # unique index trips inside this row's savepoint, so it is reported + skipped while the first commits.
    report = await import_connector_connections([_entry(good, token, b"good"), _entry(clash, token, b"clash")])
    assert report.created == 1
    assert report.skipped == 1
    assert [err for err in report.errors if clash in err and "user:alice" in err]
    assert await s.get(good) == b"good"
    assert await s.get(clash) is None


async def test_category_import_creates_then_skips(fix: _Fixture) -> None:
    token = fix.token
    new_id = f"cat-{token}"
    payload = {
        "categories": [
            {
                "id": new_id,
                "display_name": "Custom",
                "sort_order": 42,
                "created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
            }
        ]
    }
    created = await import_connector_categories(payload)
    assert created.created == 1
    assert await _category_display(new_id) == "Custom"
    # ``skip`` mode leaves an already-present id untouched — reported as skipped_existing.
    skipped = await import_connector_categories(payload, mode="skip")
    assert skipped.created == 0
    assert skipped.details["skipped_existing"] == 1


async def _category_display(category_id: str) -> str | None:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.cursor() as cur,
    ):
        await cur.execute("SELECT display_name FROM connector_category WHERE id = %s", (category_id,))
        row = await cur.fetchone()
    return None if row is None else row[0]


async def test_overwrite_restore_moves_a_warm_cache_to_the_restored_version(fix: _Fixture) -> None:
    s, token = fix.store, fix.token
    cid = fix.cid()
    await s.put(cid, b"original", create_only=True, slot=_slot(token, "user:alice"))
    exported = [e for e in await export_connector_connections() if e["connector_id"] == token]
    await s.put(cid, b"rotated", slot=_slot(token, "user:alice"))
    assert await s.get(cid) == b"rotated"  # warm at the rotated version

    report = await import_connector_connections(exported, mode="overwrite")
    assert report.updated == 1
    async with client_ctx(RedisClient, connector_store_settings().redis) as client:
        cached = await client.hgetall(s._rec_key(cid))  # pyright: ignore[reportGeneralTypeIssues]
    # create (1), rotate (2), restore (3): the cache holds the restored blob at the restored version.
    assert cached == {b"blob": b"original", b"ver": b"3"}
    assert await s.get(cid) == b"original"
