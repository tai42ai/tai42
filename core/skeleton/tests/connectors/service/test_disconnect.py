"""Tear down a connection: upstream revoke policy, local purge, and the lock that keeps an
in-flight patch from writing the record back after it was purged; and the slot claim's purge of a
lapsed holder, the same removal, before the write that claims its slot."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Literal

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import (
    ConnectionNotFoundError,
    disconnect,
    patch_sub_services,
    start_connect,
    write_sharing,
)

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record
from .conftest import ORIGIN, install_in_place, two_way_descriptor

_DISCONNECT_LOGGER = "tai42_skeleton.connectors.service.connection_service.disconnect"


async def test_disconnect_no_auth_skips_revoke(harness):
    _, records, store, _, _, _ = harness
    records[CID] = make_form_record()
    result = await disconnect(connection_id=CID)
    assert result.upstream_revoke_outcome == "skipped"
    assert CID in store.deleted


async def test_disconnect_oauth_revokes(harness, monkeypatch):
    _, records, store, _, _events, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.upstream_revoke_outcome == "success"
    assert CID in store.deleted


async def test_disconnect_with_failed_revoke_still_purges_locally(harness, monkeypatch):
    """A best-effort upstream revoke that reports failure (not a raise) must not
    block the local purge — the record is removed regardless,
    and the failed outcome is surfaced on the result."""
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="failed", http_status=500)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.upstream_revoke_outcome == "failed"
    assert result.upstream_revoke_status == 500
    assert CID in store.deleted


async def test_disconnect_connector_uninstalled_purges_locally(harness, monkeypatch):
    """With the item that shipped the connector gone, disconnect skips the upstream revoke and
    still purges the record so a retry is not wedged at 500 forever."""
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    registry.reset_registry()

    async def fake_revoke(*, descriptor, resolved, client, token):
        raise AssertionError("must not revoke when the provider is gone")

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.upstream_revoke_outcome == "skipped"
    assert result.upstream_revoke_status is None
    assert CID in store.deleted


async def test_disconnect_purges_expired_connection(harness, monkeypatch):
    """An EXPIRED connection must stay cleanable: its session has lapsed (a
    serving load reads it as missing), but disconnect loads with include_expired
    so the grant is still revoked and the record purged instead of
    stranded forever."""
    cs_mod, records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)
    store.expired.add(CID)

    # Sanity: the default serving load no longer surfaces the record.
    with pytest.raises(ConnectionNotFoundError):
        await cs_mod.load_record(CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.upstream_revoke_outcome == "success"
    assert CID in store.deleted


async def test_disconnect_under_lock_blocks_patch_from_stranding(harness, monkeypatch):
    """Disconnect holds the connection lock across its revoke and record delete, so a patch
    queued behind the lock reloads a deleted record and raises — writing nothing back."""
    cs_mod, records, store, _, _, _ = harness
    records[CID] = make_oauth_record(
        connection_id=CID,
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read", "mail.send", "cal.read"],
    )

    real_lock = asyncio.Lock()
    gate = asyncio.Event()

    @asynccontextmanager
    async def serializing_lock(cid):
        async with real_lock:
            yield

    monkeypatch.setattr(cs_mod, "connection_lock", serializing_lock)

    async def fake_revoke(*, descriptor, resolved, client, token):
        await gate.wait()  # park disconnect INSIDE the lock until released
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)

    disc = asyncio.ensure_future(disconnect(connection_id=CID))
    await asyncio.sleep(0)  # let disconnect acquire the lock and park in revoke
    patch_task = asyncio.ensure_future(
        patch_sub_services(connection_id=CID, desired=["mail", "cal"], return_url="/x", origin=ORIGIN)
    )
    await asyncio.sleep(0)  # patch now blocks on the lock held by disconnect
    gate.set()  # release disconnect → it deletes the record, frees the lock
    await disc

    with pytest.raises(ConnectionNotFoundError):
        await patch_task
    assert CID in store.deleted
    assert CID not in records


# -- the slot claim's purge of a lapsed holder: the disconnect's removal, before the claiming write ----------


def _claim_the_shared_slot(records, owner_record):
    """Share ``owner_record`` (a live private connection): the write claims its connector's shared slot."""
    records[owner_record.connection_id] = owner_record
    return write_sharing(owner_record.rewritten({"visibility": "shared", "shared_with": "*"}))


def _hold_the_shared_slot(store, records, holder, *, lapsed: bool) -> None:
    records[holder.connection_id] = holder
    store.slots[(holder.connector_id, None, "shared")] = holder.connection_id
    if lapsed:
        store.expired.add(holder.connection_id)


def _recording_order(monkeypatch, store, outcome: Literal["success", "failed"] = "success") -> list[tuple[str, str]]:
    """Record the revokes, deletes and puts in the order they happen."""
    order: list[tuple[str, str]] = []

    async def fake_revoke(*, descriptor, resolved, client, token):
        order.append(("revoke", token))
        return oauth_client.RevokeOutcome(outcome=outcome, http_status=200 if outcome == "success" else 500)

    real_delete, real_put = store.delete, store.put

    async def delete(connection_id):
        order.append(("delete", connection_id))
        await real_delete(connection_id)

    async def put(connection_id, blob, **kwargs):
        order.append(("put", connection_id))
        return await real_put(connection_id, blob, **kwargs)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    monkeypatch.setattr(store, "delete", delete)
    monkeypatch.setattr(store, "put", put)
    return order


async def test_a_share_claiming_a_slot_its_owners_lapsed_record_holds_revokes_its_grant_then_purges_it(
    harness, monkeypatch
):
    _, records, store, _, _, _ = harness
    _hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, visibility="shared"), lapsed=True)
    order = _recording_order(monkeypatch, store)
    await _claim_the_shared_slot(records, make_oauth_record(connection_id=CID))
    assert order == [("revoke", "refresh-tok"), ("delete", CID2), ("put", CID)]
    assert records[CID].visibility == "shared"
    assert store.slots[("acme", None, "shared")] == CID


async def test_a_connect_claiming_a_slot_its_owners_lapsed_record_holds_revokes_its_grant_then_purges_it(
    harness, monkeypatch
):
    _, records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID2] = make_oauth_record(connection_id=CID2)
    store.slots[("acme", OWNER, "private")] = CID2
    store.expired.add(CID2)
    order = _recording_order(monkeypatch, store)
    record = await start_connect(
        owner=OWNER, connector_id="acme", way="token", fields={"token": "t"}, return_url="/connections", origin=ORIGIN
    )
    assert isinstance(record, ConnectionRecord)
    assert order == [("revoke", "refresh-tok"), ("delete", CID2), ("put", record.connection_id)]
    assert store.slots[("acme", OWNER, "private")] == record.connection_id


async def test_a_share_claiming_the_shared_slot_another_owners_lapsed_record_holds_purges_nothing(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    _hold_the_shared_slot(
        store, records, make_oauth_record(connection_id=CID2, owner="user:bob", visibility="shared"), lapsed=True
    )
    order = _recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError, match="the deployment already shares a connection for acme"):
        await _claim_the_shared_slot(records, make_oauth_record(connection_id=CID))
    assert order == [("put", CID)]
    assert records[CID2].owner == "user:bob"
    assert CID2 not in store.deleted
    assert store.slots[("acme", None, "shared")] == CID2


async def test_a_refused_revoke_on_the_purge_is_one_warning_naming_the_connection_and_its_connector(
    harness, monkeypatch, caplog
):
    _, records, store, _, _, _ = harness
    _hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, visibility="shared"), lapsed=True)
    order = _recording_order(monkeypatch, store, outcome="failed")
    with caplog.at_level(logging.WARNING, logger=_DISCONNECT_LOGGER):
        await _claim_the_shared_slot(records, make_oauth_record(connection_id=CID))
    lines = [r for r in caplog.records if r.name == _DISCONNECT_LOGGER]
    assert [r.levelno for r in lines] == [logging.WARNING]
    assert CID2 in lines[0].getMessage()
    assert "acme" in lines[0].getMessage()
    assert order == [("revoke", "refresh-tok"), ("delete", CID2), ("put", CID)]
    assert store.slots[("acme", None, "shared")] == CID


async def test_a_lapsed_form_holder_is_purged_with_no_revoke(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    _hold_the_shared_slot(store, records, make_form_record(connection_id=CID2, visibility="shared"), lapsed=True)
    order = _recording_order(monkeypatch, store)
    await _claim_the_shared_slot(records, make_form_record(connection_id=CID))
    assert order == [("delete", CID2), ("put", CID)]
    assert store.slots[("widgets", None, "shared")] == CID


async def test_a_lapsed_holder_written_back_live_under_its_lock_keeps_its_slot(harness, monkeypatch):
    cs_mod, records, store, _, _, _ = harness
    _hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, visibility="shared"), lapsed=True)

    @asynccontextmanager
    async def a_refresh_lands_first(cid):
        # A refresh write-back held the lock and reset the holder's session before the purge entered.
        store.expired.discard(cid)
        yield

    monkeypatch.setattr(cs_mod, "connection_lock", a_refresh_lands_first)
    order = _recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError):
        await _claim_the_shared_slot(records, make_oauth_record(connection_id=CID))
    assert order == [("put", CID)]
    assert CID2 in records
    assert store.slots[("acme", None, "shared")] == CID2


async def test_a_live_holder_is_never_purged(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    _hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, visibility="shared"), lapsed=False)
    order = _recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError):
        await _claim_the_shared_slot(records, make_oauth_record(connection_id=CID))
    assert order == [("put", CID)]
    assert CID2 in records


async def test_a_write_that_keeps_its_own_slot_never_purges_its_own_record(harness, monkeypatch):
    cs_mod, records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility="shared")
    _hold_the_shared_slot(store, records, held, lapsed=False)
    serving_load = cs_mod.load_record_with_blob

    async def load_then_lapse(cid, *, include_expired=False):
        # The session lapses between the serving load and the purge's read of the slot's lapsed holders.
        loaded = await serving_load(cid, include_expired=include_expired)
        store.expired.add(cid)
        return loaded

    monkeypatch.setattr(cs_mod, "load_record_with_blob", load_then_lapse)
    order = _recording_order(monkeypatch, store)
    # A connection is shared with the whole deployment, so a re-share writes the slot it already holds.
    await write_sharing(held.rewritten({"visibility": "shared", "shared_with": "*"}))
    assert order == [("put", CID)]
    assert records[CID].shared_with == "*"
    assert store.slots[("acme", None, "shared")] == CID
    assert CID not in store.deleted
