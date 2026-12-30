"""A connection revoked in place: the grant at the vendor first, then the record ``revoked`` holding nothing."""

from __future__ import annotations

import logging

import pytest
from tai42_contract.connectors.models import ConnectionRecord

from tai42_skeleton.connectors.service.connection_service.revocation import remove_revoked_connection, revoke_connection

from ..conftest import CID, OWNER, make_form_record, make_oauth_record
from .conftest import hold_the_private_slot, install_in_place, recording_order, without_its_sign_in


def _assert_revoked(record: ConnectionRecord, vendor_revocation: str | None) -> None:
    assert (record.state, record.state_text, record.vendor_revocation) == ("revoked", None, vendor_revocation)
    assert (record.access_token, record.refresh_token, record.access_token_expires_at) == (None, None, None)
    assert record.config_values == {}
    assert (record.owner, record.visibility) == (OWNER, "private")


@pytest.mark.parametrize("lapsed", [False, True], ids=["working", "lapsed"])
async def test_the_grant_is_revoked_at_the_vendor_before_the_record_is_written_revoked(harness, monkeypatch, lapsed):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID), lapsed=lapsed)
    order = recording_order(monkeypatch, store)

    assert await revoke_connection(CID) == "revoked"

    assert order == [("revoke", "refresh-tok"), ("put", CID)]
    _assert_revoked(records[CID], "revoked")
    assert store.slots[("acme", OWNER, "private")] == CID
    assert store.deleted == []


async def test_a_grant_the_vendor_did_not_revoke_stops_nothing_and_is_kept_on_the_record(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID))
    recording_order(monkeypatch, store, outcome="failed")

    assert await revoke_connection(CID) == "failed"

    _assert_revoked(records[CID], "failed")


async def test_a_form_connection_sends_nothing_and_keeps_no_vendor_answer(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_form_record(connection_id=CID))
    order = recording_order(monkeypatch, store)

    assert await revoke_connection(CID) is None

    assert order == [("put", CID)]
    _assert_revoked(records[CID], None)


async def test_a_connection_whose_sign_in_the_connector_no_longer_offers_is_revoked(harness, monkeypatch, caplog):
    _, records, store, _, _, _ = harness
    install_in_place(without_its_sign_in())
    records[CID] = make_oauth_record()
    order = recording_order(monkeypatch, store)
    with caplog.at_level(logging.WARNING):
        assert await revoke_connection(CID) == "failed"
    assert order == [("put", CID)]
    _assert_revoked(records[CID], "failed")
    assert f"not revoking the grant of connection {CID}" in caplog.text


async def test_a_connection_whose_secrets_cannot_be_opened_is_revoked(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    records[CID] = make_oauth_record()
    store.blobs[CID] = b"sealed by a key that is gone"
    order = recording_order(monkeypatch, store)
    assert await revoke_connection(CID) == "failed"
    assert order == [("put", CID)]
    _assert_revoked(records[CID], "failed")


async def test_a_revoked_connection_is_revoked_no_further(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID))
    order = recording_order(monkeypatch, store)
    await revoke_connection(CID)
    order.clear()

    assert await revoke_connection(CID) == "revoked"

    assert order == []


async def test_a_revoked_connection_is_removed_with_nothing_sent_to_the_vendor(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID))
    order = recording_order(monkeypatch, store)
    await revoke_connection(CID)
    order.clear()

    assert await remove_revoked_connection(CID) is True

    assert order == [("delete", CID)]
    assert store.deleted == [CID]
    assert await remove_revoked_connection(CID) is False


async def test_a_connection_not_revoked_is_never_removed_with_its_grant(harness, monkeypatch):
    _, records, store, _, _, _ = harness
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID))
    recording_order(monkeypatch, store)

    with pytest.raises(ValueError, match="is not revoked"):
        await remove_revoked_connection(CID)

    assert store.deleted == []
