"""The share's replacement of the deployment's shared connection of a ``one`` connector.

A share of a connection where the deployment shares another revokes that one's grant at the vendor,
writes it its owner's private one in state ``revoked`` with the reason as its text, then marks the
sharer's connection shared; the shared one shared again is answered unchanged.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError, FlowOperation, StartConnectResult

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.service.connection_service import replacement as replacement_mod
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.share import write_sharing
from tai42_skeleton.connectors.service.connection_service.start import start_connect, start_reconnect

from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record
from .conftest import (
    ORIGIN,
    PURGE_LOGGER,
    _flow,
    _token_response,
    assert_one_purge_warning,
    hold_the_private_slot,
    hold_the_shared_slot,
    install_in_place,
    recording_order,
    two_way_descriptor,
    without_its_sign_in,
)

CID3 = "33333333-3333-4333-8333-333333333333"
BOB = "user:bob"
BESIDE_THE_PRIVATE_ONE = r"^you already have a connection for Acme: disconnect one of them$"
NAMES = {OWNER: "Alice Doe", BOB: "Bob Roe"}


@pytest.fixture(autouse=True)
def display_names(monkeypatch):
    async def principal_display_name(user_id: str) -> str:
        return NAMES[user_id]

    monkeypatch.setattr(replacement_mod, "principal_display_name", principal_display_name)


def _reasons(sharer: str, before: datetime) -> set[str]:
    """The reason text a write between ``before`` and now carries: one of the two UTC dates it may fall on."""
    days = {before.date().isoformat(), datetime.now(UTC).date().isoformat()}
    return {f"replaced by {NAMES[sharer]}'s shared connection on {day}" for day in days}


def _share(records, record: ConnectionRecord):
    records.setdefault(record.connection_id, record)
    return write_sharing(record.rewritten({"visibility": "shared", "shared_with": "*"}))


def _assert_replaced(record: ConnectionRecord, reasons: set[str], vendor_revocation: str | None) -> None:
    assert (record.visibility, record.shared_with, record.state) == ("private", None, "revoked")
    assert record.state_text in reasons
    assert record.vendor_revocation == vendor_revocation
    assert (record.access_token, record.refresh_token, record.access_token_expires_at) == (None, None, None)
    assert record.config_values == {}


@pytest.mark.parametrize("lapsed", [False, True], ids=["working", "lapsed"])
async def test_a_share_replaces_another_administrators_shared_connection(harness, monkeypatch, lapsed):
    records, store, _, _, _ = harness
    hold_the_shared_slot(
        store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"), lapsed=lapsed
    )
    order = recording_order(monkeypatch, store)
    before = datetime.now(UTC)
    await _share(records, make_oauth_record(connection_id=CID))
    assert order == [("revoke", "refresh-tok"), ("put", CID2), ("put", CID)]
    _assert_replaced(records[CID2], _reasons(OWNER, before), "revoked")
    assert records[CID2].owner == BOB
    assert not store.lapsed(CID2)
    assert store.slots[("acme", BOB, "private")] == CID2
    assert (records[CID].visibility, records[CID].shared_with) == ("shared", "*")
    assert store.slots[("acme", None, "shared")] == CID
    assert store.deleted == []


async def test_a_form_holder_is_replaced_with_nothing_sent_and_no_vendor_revocation(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_form_record(connection_id=CID2, owner=BOB, visibility="shared"))
    order = recording_order(monkeypatch, store)
    before = datetime.now(UTC)
    await _share(records, make_form_record(connection_id=CID))
    assert order == [("put", CID2), ("put", CID)]
    _assert_replaced(records[CID2], _reasons(OWNER, before), None)
    assert store.slots[("widgets", None, "shared")] == CID


async def test_a_revoke_the_vendor_refuses_stops_nothing_and_is_read_on_the_replaced_record(
    harness, monkeypatch, caplog
):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    order = recording_order(monkeypatch, store, outcome="failed")
    before = datetime.now(UTC)
    with caplog.at_level(logging.WARNING):
        await _share(records, make_oauth_record(connection_id=CID))
    assert order == [("revoke", "refresh-tok"), ("put", CID2), ("put", CID)]
    _assert_replaced(records[CID2], _reasons(OWNER, before), "failed")
    assert records[CID].shared


async def test_a_holder_whose_sign_in_the_connector_no_longer_offers_is_replaced(harness, monkeypatch, caplog):
    records, store, _, _, _ = harness
    install_in_place(without_its_sign_in())
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    order = recording_order(monkeypatch, store)
    before = datetime.now(UTC)
    with caplog.at_level(logging.WARNING):
        await _share(records, make_oauth_record(connection_id=CID))
    assert order == [("put", CID2), ("put", CID)]
    _assert_replaced(records[CID2], _reasons(OWNER, before), "failed")
    assert f"not revoking the grant of connection {CID2}" in caplog.text


async def test_the_owners_own_share_replaces_their_own_shared_connection(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, visibility="shared"))
    own = make_oauth_record(connection_id=CID)
    hold_the_private_slot(store, records, own)
    order = recording_order(monkeypatch, store)
    before = datetime.now(UTC)
    await _share(records, own)
    # The private slot is the sharer's own at the replaced record's write: refused there, it is written beside.
    assert order == [("revoke", "refresh-tok"), ("put", CID2), ("put", CID2), ("put", CID)]
    _assert_replaced(records[CID2], _reasons(OWNER, before), "revoked")
    assert records[CID].shared
    assert CID2 not in store.slots.values()
    assert store.slots[("acme", None, "shared")] == CID


async def test_the_shared_one_shared_again_is_answered_unchanged(harness, monkeypatch):
    records, store, _, _, _ = harness
    held = make_oauth_record(connection_id=CID, visibility="shared")
    hold_the_shared_slot(store, records, held)
    order = recording_order(monkeypatch, store)
    await _share(records, held)
    assert order == []
    assert records[CID] == held
    assert store.slots[("acme", None, "shared")] == CID


async def test_a_share_that_loses_the_slot_to_another_share_replaces_that_one_too(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    rival = make_form_record(connection_id=CID3, connector_id="acme", owner=BOB, visibility="shared")
    order = recording_order(monkeypatch, store)
    recording_put = store.put
    landed = False

    async def a_rival_share_lands_first(connection, **kwargs):
        nonlocal landed
        if connection.facts.connection_id == CID and not landed:
            landed = True
            hold_the_shared_slot(store, records, rival)
        return await recording_put(connection, **kwargs)

    monkeypatch.setattr(store, "put", a_rival_share_lands_first)
    await _share(records, make_oauth_record(connection_id=CID))
    # The rival's owner's private slot is the first replaced record's by then: the rival is written beside.
    assert order == [
        ("revoke", "refresh-tok"),
        ("put", CID2),
        ("put", CID),
        ("put", CID3),
        ("put", CID3),
        ("put", CID),
    ]
    assert records[CID3].state == "revoked"
    assert store.slots[("acme", None, "shared")] == CID


async def test_a_replaced_record_beside_its_owners_private_one_holds_no_slot_and_its_reconnect_meets_the_409(
    harness, monkeypatch
):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID3, owner=BOB))
    recording_order(monkeypatch, store)
    await _share(records, make_oauth_record(connection_id=CID))
    assert records[CID2].state == "revoked"
    assert store.slots[("acme", BOB, "private")] == CID3
    assert CID2 not in store.slots.values()
    with pytest.raises(ConnectionConflictError, match=BESIDE_THE_PRIVATE_ONE):
        await start_reconnect(connection_id=CID2, way=None, fields={}, return_url=None, origin=ORIGIN)


async def test_a_replaced_record_its_owner_holds_alone_takes_the_private_slot_and_reconnects(harness, monkeypatch):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    recording_order(monkeypatch, store)
    await _share(records, make_oauth_record(connection_id=CID))
    assert store.slots[("acme", BOB, "private")] == CID2
    started = await start_reconnect(connection_id=CID2, way=None, fields={}, return_url=None, origin=ORIGIN)
    assert isinstance(started, StartConnectResult)


async def test_a_name_that_cannot_be_read_leaves_the_holder_untouched_with_no_revoke_sent(harness, monkeypatch):
    records, store, _, _, _ = harness
    holder = make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared")
    hold_the_shared_slot(store, records, holder)
    order = recording_order(monkeypatch, store)

    async def principal_display_name(user_id: str) -> str:
        raise LookupError(f"no principal {user_id}")

    monkeypatch.setattr(replacement_mod, "principal_display_name", principal_display_name)
    with pytest.raises(LookupError, match="no principal"):
        await _share(records, make_oauth_record(connection_id=CID))
    assert order == []
    assert records[CID2] == holder
    assert store.slots[("acme", None, "shared")] == CID2


async def test_a_replaced_records_consent_toggle_beside_its_owners_private_one_is_refused_at_its_start(
    harness, monkeypatch
):
    records, store, flows, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID3, owner=BOB))
    recording_order(monkeypatch, store)
    await _share(records, make_oauth_record(connection_id=CID))
    replaced = records[CID2]
    with pytest.raises(ConnectionConflictError, match=BESIDE_THE_PRIVATE_ONE):
        await patch_sub_services(connection_id=CID2, desired=["mail", "cal"], return_url=None, origin=ORIGIN)
    assert flows == {}
    assert records[CID2] == replaced


@pytest.mark.parametrize("operation", [FlowOperation.RECONNECT, FlowOperation.TOGGLE_SUBSERVICE_ON])
async def test_a_replaced_records_completion_beside_its_owners_private_one_meets_the_409_and_revokes_its_fresh_grant(
    harness, monkeypatch, caplog, operation
):
    records, store, flows, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    order = recording_order(monkeypatch, store)
    await _share(records, make_oauth_record(connection_id=CID))
    flow = _flow(operation=operation, reconnect_cid=CID2)
    flows[flow.flow_id] = flow
    # The owner connected a private one while the completion's sign-in was open.
    records[CID2] = records[CID2].rewritten({"single": False})
    hold_the_private_slot(store, records, make_oauth_record(connection_id=CID3, owner=BOB))
    order.clear()

    async def exchange(**kwargs):
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ConnectionConflictError, match=BESIDE_THE_PRIVATE_ONE),
    ):
        await complete_connect(flow_id=flow.flow_id, code="auth")
    assert order == [("put", CID2), ("revoke", "rt")]
    assert "revoked orphaned fresh grant for connector acme (outcome=success)" in caplog.text
    assert records[CID2].state == "revoked"


# -- the claim of the owner's private slot a lapsed record of theirs holds: the holder purged at the write -------


def _lapsed_private(owner: str = BOB) -> ConnectionRecord:
    """``owner``'s private connection of ``acme`` ``CID3``, its grant's refresh token ``lapsed-tok``."""
    return make_oauth_record(connection_id=CID3, owner=owner).rewritten({"refresh_token": SecretStr("lapsed-tok")})


async def _replaced_beside_a_holder_that_lapsed(
    records, store, monkeypatch, outcome: Literal["success", "failed"] = "success"
) -> list[tuple[str, str]]:
    """``CID2`` replaced beside its owner's live private ``CID3``, which then lapses; the order recorded from there.

    Every vendor revoke answers ``outcome``.
    """
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    hold_the_private_slot(store, records, _lapsed_private())
    order = recording_order(monkeypatch, store, outcome=outcome)
    await _share(records, make_oauth_record(connection_id=CID))
    assert CID2 not in store.slots.values()
    store.lapse(CID3)
    order.clear()
    return order


async def test_a_replaced_record_whose_owners_lapsed_private_record_holds_the_slot_purges_it_and_takes_the_slot(
    harness, monkeypatch
):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    hold_the_private_slot(store, records, _lapsed_private(), lapsed=True)
    order = recording_order(monkeypatch, store)
    await _share(records, make_oauth_record(connection_id=CID))
    assert order == [
        ("revoke", "refresh-tok"),
        ("delete", CID3),
        ("revoke", "lapsed-tok"),
        ("put", CID2),
        ("put", CID),
    ]
    assert CID3 not in records
    assert store.slots[("acme", BOB, "private")] == CID2
    started = await start_reconnect(connection_id=CID2, way=None, fields={}, return_url=None, origin=ORIGIN)
    assert isinstance(started, StartConnectResult)


async def test_a_refused_revoke_of_the_lapsed_holder_is_a_warning_and_the_replacement_goes_through(
    harness, monkeypatch, caplog
):
    records, store, _, _, _ = harness
    hold_the_shared_slot(store, records, make_oauth_record(connection_id=CID2, owner=BOB, visibility="shared"))
    hold_the_private_slot(store, records, _lapsed_private(), lapsed=True)
    recording_order(monkeypatch, store, outcome="failed")
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        await _share(records, make_oauth_record(connection_id=CID))
    assert CID3 not in records
    assert store.slots[("acme", BOB, "private")] == CID2
    assert_one_purge_warning(caplog, CID3, "acme", "failed")


@pytest.mark.parametrize("outcome", ["success", "failed"], ids=["revoked", "refused"])
async def test_a_replaced_records_reconnect_beside_a_holder_that_lapsed_purges_it_and_claims_the_slot(
    harness, monkeypatch, caplog, outcome
):
    records, store, flows, _, _ = harness
    order = await _replaced_beside_a_holder_that_lapsed(records, store, monkeypatch, outcome)
    started = await start_reconnect(connection_id=CID2, way=None, fields={}, return_url=None, origin=ORIGIN)
    assert isinstance(started, StartConnectResult)
    assert order == []

    async def exchange(**kwargs):
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        await complete_connect(flow_id=next(iter(flows)), code="auth")
    assert order == [("delete", CID3), ("revoke", "lapsed-tok"), ("put", CID2)]
    assert CID3 not in records
    assert store.slots[("acme", BOB, "private")] == CID2
    assert records[CID2].state == "connected"
    assert_one_purge_warning(caplog, CID3, "acme", outcome)


@pytest.mark.parametrize("outcome", ["success", "failed"], ids=["revoked", "refused"])
async def test_a_replaced_records_reconnect_under_a_form_way_beside_a_holder_that_lapsed_purges_it_at_the_rewrite(
    harness, monkeypatch, caplog, outcome
):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    order = await _replaced_beside_a_holder_that_lapsed(records, store, monkeypatch, outcome)
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        remade = await start_reconnect(
            connection_id=CID2, way="token", fields={"token": "t"}, return_url=None, origin=ORIGIN
        )
    assert isinstance(remade, ConnectionRecord)
    assert order == [("delete", CID3), ("revoke", "lapsed-tok"), ("put", CID2)]
    assert CID3 not in records
    assert store.slots[("acme", BOB, "private")] == CID2
    assert records[CID2].way == "token"
    assert_one_purge_warning(caplog, CID3, "acme", outcome)


@pytest.mark.parametrize("outcome", ["success", "failed"], ids=["revoked", "refused"])
async def test_a_replaced_records_consent_toggle_beside_a_holder_that_lapsed_purges_it_at_the_completion(
    harness, monkeypatch, caplog, outcome
):
    records, store, flows, _, _ = harness
    order = await _replaced_beside_a_holder_that_lapsed(records, store, monkeypatch, outcome)
    started = await patch_sub_services(connection_id=CID2, desired=["mail", "cal"], return_url=None, origin=ORIGIN)
    assert started.consent_required
    assert order == []

    async def exchange(**kwargs):
        return _token_response(granted_scopes=["mail.read", "mail.send", "cal.read"])

    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        await complete_connect(flow_id=next(iter(flows)), code="auth")
    assert order == [("delete", CID3), ("revoke", "lapsed-tok"), ("put", CID2)]
    assert CID3 not in records
    assert store.slots[("acme", BOB, "private")] == CID2
    assert records[CID2].enabled_sub_services == ["cal", "mail"]
    assert_one_purge_warning(caplog, CID3, "acme", outcome)


async def test_an_inline_toggle_of_a_record_holding_no_slot_claims_nothing(harness, monkeypatch):
    records, store, _, _, _ = harness
    order = await _replaced_beside_a_holder_that_lapsed(records, store, monkeypatch)
    records[CID2] = records[CID2].rewritten({"enabled_sub_services": ["mail", "cal"]})
    result = await patch_sub_services(connection_id=CID2, desired=["mail"], return_url=None, origin=ORIGIN)
    assert not result.consent_required
    assert order == [("put", CID2)]
    assert CID3 in records
    assert store.slots[("acme", BOB, "private")] == CID3


async def test_the_owners_connect_beside_a_replaced_record_and_a_holder_that_lapsed_purges_the_holder(
    harness, monkeypatch
):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    order = await _replaced_beside_a_holder_that_lapsed(records, store, monkeypatch)
    made = await start_connect(
        owner=BOB, connector_id="acme", way="token", fields={"token": "t"}, return_url=None, origin=ORIGIN
    )
    assert isinstance(made, ConnectionRecord)
    assert order == [("delete", CID3), ("revoke", "lapsed-tok"), ("put", made.connection_id)]
    assert store.slots[("acme", BOB, "private")] == made.connection_id
    assert records[CID2].state == "revoked"
