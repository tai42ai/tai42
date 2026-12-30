"""A REAL Postgres + Redis round-trip of the connector backup sections: the encrypted
connection records restored under their original UUID ids with the ciphertext ``BYTEA``
carried verbatim, the per-row savepoint that isolates a held slot (the partial unique index of a ``one``
connector's slot) to a single reported error while the rest still land, and the category
import's create/skip counts — behavior the fake pool cannot exhibit (the real constraint,
the real bytea, the real savepoint).

The SQL round-trip is pinned without a live store in ``test_store_backup.py``; only a real
database exercises the constraint + savepoint. It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``
and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres (plus a live
``CONNECTOR_STORE_REDIS_URL`` for the cache invalidation). Selected without them, it fails."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from psycopg.errors import CheckViolation
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.backup import (
    export_connector_connections,
    import_connector_categories,
    import_connector_connections,
)
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore, StoredClientRow
from tai42_skeleton.utils.redis_typing import awaited

from .token_store_run import TokenStoreRun, real_token_store_run

pytestmark = pytest.mark.integration


@pytest.fixture
async def fix() -> AsyncIterator[TokenStoreRun]:
    async with real_token_store_run("prov_it", needs="the UNIQUE constraint + per-row savepoint + real bytea") as run:
        await run.drop_connections()
        await _drop_categories(run)
        yield run
        await _drop_categories(run)


async def _drop_categories(run: TokenStoreRun) -> None:
    await execute_store_sql("DELETE FROM connector_category WHERE id LIKE %s", (f"cat-{run.token}%",))


async def test_connection_records_round_trip_verbatim(fix: TokenStoreRun) -> None:
    s, token = fix.store, fix.token
    first = fix.connection(
        b"cipher-1",
        details={"email": "alice@acme.test"},
        settings={"max_items": 5, "group": {"names": ["a", "b"]}},
        enabled_sub_services=["mail"],
    )
    second = fix.connection(b"cipher-2", owner="user:bob")
    await s.put(first, create_only=True)
    await s.put(second, create_only=True)

    exported = [e for e in await export_connector_connections() if e["connector_id"] == token]
    # The ciphertext is carried base64 AS-IS — never decrypted, so the KEK boundary is never
    # crossed by the round-trip.
    assert {base64.b64decode(e["encrypted_blob_b64"]) for e in exported} == {b"cipher-1", b"cipher-2"}

    await fix.drop_connections()
    report = await import_connector_connections(exported)
    assert (report.errors, report.created) == ([], 2)
    for connection in (first, second):
        assert await s.get(connection.facts.connection_id) == connection


async def test_a_held_slot_is_isolated_to_one_reported_error(fix: TokenStoreRun) -> None:
    s = fix.store
    good, clash = fix.connection(b"good", visibility="shared"), fix.connection(b"clash", visibility="shared")
    for connection in (good, clash):
        await s.put(connection, create_only=True)
        exported = [e for e in await export_connector_connections() if e["connector_id"] == fix.token]
        await fix.drop_connections()
        if connection is good:
            payload = exported
    # The real partial unique index trips inside the second row's savepoint, so it is reported and
    # skipped while the first commits.
    report = await import_connector_connections([*payload, *exported])
    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [
        f"connection '{clash.facts.connection_id}': connector '{fix.token}' already holds a shared connection"
    ]
    assert await s.get(good.facts.connection_id) == good
    assert await s.get(clash.facts.connection_id) is None


async def test_category_import_creates_then_skips(fix: TokenStoreRun) -> None:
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
    display = await fetch_store_value("SELECT display_name FROM connector_category WHERE id = %s", (category_id,))
    assert display is None or isinstance(display, str)
    return display


async def test_overwrite_restore_moves_a_warm_cache_to_the_restored_version(fix: TokenStoreRun) -> None:
    s = fix.store
    original = fix.connection(b"original")
    connection_id = original.facts.connection_id
    await s.put(original, create_only=True)
    exported = [e for e in await export_connector_connections() if e["connector_id"] == fix.token]
    await s.put(replace(original, blob=b"rotated"))
    assert await s.get(connection_id) == replace(original, blob=b"rotated")

    report = await import_connector_connections(exported, mode="overwrite")
    assert report.updated == 1
    async with client_ctx(RedisClient, connector_store_settings().redis) as client:
        cached = await awaited(client.hgetall(s._cache.key(connection_id)))
    version = await fetch_store_value(
        "SELECT cache_version FROM connector_connections WHERE connection_id = %s", (connection_id,)
    )
    assert (cached[b"blob"], cached[b"ver"]) == (b"original", str(version).encode())
    assert await s.get(connection_id) == original


async def test_a_client_restore_that_fails_midway_leaves_no_row(fix: TokenStoreRun) -> None:
    store = ConnectorClientStore()
    now = datetime.now(UTC)
    row = StoredClientRow(
        client_row_id=fix.cid(),
        connector_id=fix.token,
        issuer="https://as.example.com",
        client_id="a",
        source="dynamic",
        redirect_uri=None,
        secret_expires_at=None,
        dead=False,
        encrypted_blob=b"sealed",
        created_at=now,
        updated_at=now,
    )
    second = replace(row, client_row_id=fix.cid(), client_id="b")
    third = replace(row, client_row_id=fix.cid(), client_id="c", source="neither")  # pyright: ignore[reportArgumentType]

    with pytest.raises(CheckViolation):
        await store.restore([row, second, third], overwrite=False)

    assert [one for one in await store.enumerate_rows() if one.connector_id == fix.token] == []
