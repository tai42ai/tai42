"""Tear down a connection: upstream revoke policy, local purge, and the lock that keeps an
in-flight patch from writing the record back after it was purged; and the slot claim's purge of a
lapsed holder, the same removal, before the write that claims its slot."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_kit.time_testing import park_until

from tai42_skeleton.connectors.connection_steps import register_connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service.disconnect import disconnect
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.share import write_sharing
from tai42_skeleton.connectors.service.connection_service.start import start_connect, start_reconnect
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_record

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record
from .conftest import (
    LOCK_READERS,
    ORIGIN,
    PURGE_LOGGER,
    assert_one_purge_warning,
    hold_the_private_slot,
    install_in_place,
    recording_order,
    two_way_descriptor,
    without_its_sign_in,
)


async def test_disconnect_no_auth_skips_revoke(harness):
    records, store, _, _, _ = harness
    records[CID] = make_form_record()
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "skipped"
    assert CID in store.deleted


async def test_disconnect_oauth_revokes(harness, monkeypatch):
    records, store, _, _events, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "revoked"
    assert CID in store.deleted


async def test_disconnect_of_a_revoked_oauth_record_holding_no_grant_sends_no_revoke(harness, monkeypatch):
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID).rewritten(
        {"state": "revoked", "access_token": None, "refresh_token": None, "access_token_expires_at": None}
    )
    order = recording_order(monkeypatch, store)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "skipped"
    assert order == [("delete", CID)]


async def test_disconnect_with_failed_revoke_still_purges_locally(harness, monkeypatch):
    """A best-effort upstream revoke that reports failure (not a raise) must not
    block the local purge — the record is removed regardless,
    and the failed outcome is surfaced on the result."""
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="failed", http_status=500)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert result.vendor_status == 500
    assert CID in store.deleted


async def test_disconnect_connector_uninstalled_purges_locally(harness, monkeypatch):
    """With the item that shipped the connector gone, no endpoint is known to revoke the grant at:
    the record is purged all the same."""
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)

    registry.reset_registry()

    async def fake_revoke(*, descriptor, resolved, client, token):
        raise AssertionError("must not revoke when the provider is gone")

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "skipped"
    assert result.vendor_status is None
    assert CID in store.deleted


async def test_a_connection_whose_secrets_cannot_be_opened_is_disconnected_and_its_owner_connects_again(
    harness, monkeypatch, caplog
):
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record()
    store.blobs[CID] = b"sealed by a key that is gone"
    order = recording_order(monkeypatch, store)
    with caplog.at_level(logging.WARNING):
        result = await disconnect(connection_id=CID)
    assert (result.vendor_revocation, result.vendor_status) == ("failed", None)
    assert order == [("delete", CID)]
    assert CID in caplog.text
    made = await _connect()
    assert list(records) == [made.connection_id]


async def test_a_connection_whose_sign_in_the_connector_no_longer_offers_is_disconnected(harness, monkeypatch, caplog):
    records, store, _, _, _ = harness
    install_in_place(without_its_sign_in())
    records[CID] = make_oauth_record()
    order = recording_order(monkeypatch, store)
    with caplog.at_level(logging.WARNING):
        result = await disconnect(connection_id=CID)
    assert (result.vendor_revocation, result.vendor_status) == ("failed", None)
    assert order == [("delete", CID)]
    assert f"not revoking the grant of connection {CID}" in caplog.text


async def test_disconnect_purges_expired_connection(harness, monkeypatch):
    """An EXPIRED connection must stay cleanable: its session has lapsed (a
    serving load reads it as missing), but disconnect loads with include_expired
    so the grant is still revoked and the record purged instead of
    stranded forever."""
    records, store, _, _, _ = harness
    records[CID] = make_oauth_record(connection_id=CID)
    store.lapse(CID)

    # Sanity: the default serving load no longer surfaces the record.
    with pytest.raises(ConnectionNotFoundError):
        await load_record(CID)

    async def fake_revoke(*, descriptor, resolved, client, token):
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "revoked"
    assert CID in store.deleted


async def test_disconnect_under_lock_blocks_patch_from_stranding(harness, monkeypatch):
    """Disconnect holds the connection lock across its revoke and record delete, so a patch
    queued behind the lock reloads a deleted record and raises — writing nothing back."""
    records, store, _, _, _ = harness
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

    for module in LOCK_READERS:
        monkeypatch.setattr(module, "connection_lock", serializing_lock)

    async def fake_revoke(*, descriptor, resolved, client, token):
        await park_until(gate)  # park disconnect INSIDE the lock until released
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


# -- the claim's purge of its owner's lapsed private holder: the disconnect's removal, before the write ------


async def _connect(connector_id: str = "acme") -> ConnectionRecord:
    """The owner's connect of ``connector_id`` under a ``form`` way: the insert that claims its private slot."""
    if connector_id == "acme":
        install_in_place(two_way_descriptor())
        made = await start_connect(
            owner=OWNER, connector_id="acme", way="token", fields={"token": "t"}, return_url="/c", origin=ORIGIN
        )
    else:
        made = await start_connect(
            owner=OWNER, connector_id=connector_id, way="key", fields={"api_key": "k"}, return_url="/c", origin=ORIGIN
        )
    assert isinstance(made, ConnectionRecord)
    return made


async def test_a_connect_claiming_a_slot_its_owners_lapsed_record_holds_purges_it_then_revokes_its_grant(
    harness, monkeypatch
):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2), lapsed=True)
    order = recording_order(monkeypatch, store)
    record = await _connect()
    assert order == [("delete", CID2), ("revoke", "refresh-tok"), ("put", record.connection_id)]
    assert store.slots[("acme", OWNER, "private")] == record.connection_id


async def test_a_refused_revoke_on_the_purge_is_one_warning_naming_the_connection_and_its_connector(
    harness, monkeypatch, caplog
):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2), lapsed=True)
    order = recording_order(monkeypatch, store, outcome="failed")
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        record = await _connect()
    assert_one_purge_warning(caplog, CID2, "acme", "failed")
    assert order == [("delete", CID2), ("revoke", "refresh-tok"), ("put", record.connection_id)]


async def test_a_lapsed_form_holder_is_purged_with_no_revoke(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_form_record(connection_id=CID2), lapsed=True)
    order = recording_order(monkeypatch, store)
    record = await _connect("widgets")
    assert order == [("delete", CID2), ("put", record.connection_id)]
    assert store.slots[("widgets", OWNER, "private")] == record.connection_id


async def test_a_lapsed_holder_written_back_live_before_the_purge_keeps_its_slot(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2), lapsed=True)
    purge = store.delete_lapsed_slot_holder

    async def a_refresh_lands_first(slot, *, claimant):
        records[CID2] = make_oauth_record(connection_id=CID2)
        return await purge(slot, claimant=claimant)

    monkeypatch.setattr(store, "delete_lapsed_slot_holder", a_refresh_lands_first)
    order = recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError, match=r"^you already have a connection for Acme"):
        await _connect()
    assert [step for step, _ in order] == ["put"]
    assert CID2 in records
    assert store.slots[("acme", OWNER, "private")] == CID2


async def test_another_owners_lapsed_private_holder_is_never_reached(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2, owner="user:bob"), lapsed=True)
    order = recording_order(monkeypatch, store)
    record = await _connect()
    assert order == [("put", record.connection_id)]
    assert CID2 in records


@pytest.mark.parametrize("outcome", ["success", "failed"], ids=["revoked", "refused"])
async def test_an_unshare_claiming_a_slot_its_owners_lapsed_record_holds_purges_it_then_revokes_its_grant(
    harness, monkeypatch, caplog, outcome
):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2), lapsed=True)
    shared = make_oauth_record(connection_id=CID, visibility="shared")
    records[CID] = shared
    order = recording_order(monkeypatch, store, outcome=outcome)
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        await write_sharing(shared.rewritten({"visibility": "private", "shared_with": None}))
    assert_one_purge_warning(caplog, CID2, "acme", outcome)
    assert order == [("delete", CID2), ("revoke", "refresh-tok"), ("put", CID)]
    assert CID2 not in records
    assert (records[CID].visibility, records[CID].shared_with) == ("private", None)
    assert store.slots[("acme", OWNER, "private")] == CID


async def test_an_unshare_beside_a_live_private_holder_meets_the_409_and_purges_nothing(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID2))
    shared = make_oauth_record(connection_id=CID, visibility="shared")
    records[CID] = shared
    order = recording_order(monkeypatch, store)
    with pytest.raises(ConnectionConflictError, match=r"^you already have a connection for Acme"):
        await write_sharing(shared.rewritten({"visibility": "private", "shared_with": None}))
    assert order == [("put", CID)]
    assert CID2 in records
    assert records[CID] == shared


async def test_a_write_whose_own_record_lapsed_meanwhile_purges_nothing_and_takes_its_slot(harness, monkeypatch):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID))
    order = recording_order(monkeypatch, store)

    async def the_session_lapses(connection):
        # The record's own session lapses between its load and its write.
        store.lapse(CID)

    register_connection_steps("acme", ConnectionSteps(after_connect=the_session_lapses))
    await start_reconnect(connection_id=CID, way="token", fields={"token": "t"}, return_url=None, origin=ORIGIN)
    assert order == [("put", CID), ("revoke", "refresh-tok"), ("put", CID)]
    assert records[CID].way == "token"
    assert store.slots[("acme", OWNER, "private")] == CID
