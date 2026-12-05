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
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.backup import (
    export_connector_connections,
    import_connector_categories,
    import_connector_connections,
)

from .token_store_run import TokenStoreRun, real_token_store_run

pytestmark = pytest.mark.integration


@pytest.fixture
async def fix() -> AsyncIterator[TokenStoreRun]:
    async with real_token_store_run("prov-it", needs="the UNIQUE constraint + per-row savepoint + real bytea") as run:
        await run.drop_connections()
        await _drop_categories(run)
        yield run
        await _drop_categories(run)


async def _drop_categories(run: TokenStoreRun) -> None:
    await execute_store_sql("DELETE FROM connector_category WHERE id LIKE %s", (f"cat-{run.token}%",))


async def test_connection_records_round_trip_verbatim(fix: TokenStoreRun) -> None:
    s, token = fix.store, fix.token
    first, second = fix.cid(), fix.cid()
    await s.put(first, b"cipher-1", create_only=True, slot=fix.slot("user:alice"))
    await s.put(second, b"cipher-2", create_only=True, slot=fix.slot("user:bob"))

    exported = [e for e in await export_connector_connections() if e["connector_id"] == token]
    assert len(exported) == 2
    # The ciphertext is carried base64 AS-IS — never decrypted, so the KEK boundary is never
    # crossed by the round-trip.
    assert {base64.b64decode(e["encrypted_blob_b64"]) for e in exported} == {b"cipher-1", b"cipher-2"}

    await execute_store_sql("DELETE FROM connector_connections WHERE connector_id = %s", (token,))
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


async def test_a_held_slot_is_isolated_to_one_reported_error(fix: TokenStoreRun) -> None:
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
    s, token = fix.store, fix.token
    cid = fix.cid()
    await s.put(cid, b"original", create_only=True, slot=fix.slot("user:alice"))
    exported = [e for e in await export_connector_connections() if e["connector_id"] == token]
    await s.put(cid, b"rotated", slot=fix.slot("user:alice"))
    assert await s.get(cid) == b"rotated"  # warm at the rotated version

    report = await import_connector_connections(exported, mode="overwrite")
    assert report.updated == 1
    async with client_ctx(RedisClient, connector_store_settings().redis) as client:
        cached = await client.hgetall(s._rec_key(cid))  # pyright: ignore[reportGeneralTypeIssues]
    # create (1), rotate (2), restore (3): the cache holds the restored blob at the restored version.
    assert cached == {b"blob": b"original", b"ver": b"3"}
    assert await s.get(cid) == b"original"
