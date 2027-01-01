"""An act on a connection over a cache entry older than its row (a write whose cache move failed): the act decides on
the row, and where it wrote nothing the next read serves the row."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.providers import ConnectorWay, WayCredential
from tai42_contract.connectors.service import FlowOperation, StartConnectResult
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError

from tai42_skeleton.connectors.connection_steps import register_connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.service.connection_service import replacement
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.disconnect import disconnect
from tai42_skeleton.connectors.service.connection_service.ownership import connection_registration
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.persist import ConcurrentConnectionUpdateError
from tai42_skeleton.connectors.service.connection_service.revocation import (
    remove_revoked_connection,
    revoke_connection,
    revoked_record,
)
from tai42_skeleton.connectors.service.connection_service.share import write_sharing
from tai42_skeleton.connectors.service.connection_service.start import start_reconnect
from tai42_skeleton.connectors.service.connection_service.write_error import write_error
from tai42_skeleton.connectors.store.persistence import sealed_connection

from ..._fakes.caller_identity import bound_caller_identity
from ...access_control.conftest import FakeAccessControlPg, install_access_control_on
from .._connections_pg import hold_older_entry
from ..conftest import CID, CID2, OWNER, make_form_http_descriptor, make_form_record, make_oauth_record
from .conftest import ORIGIN, _flow, _token_response, install_in_place, recording_order

BOB = "user:bob"


async def test_a_connection_revoked_already_is_served_revoked(harness):
    _, store, _, _, _ = harness
    record = make_form_record()
    await hold_older_entry(store.pg, store, record, record.rewritten({"state": "revoked", "config_values": {}}))
    await revoke_connection(CID)
    assert await store.get(CID) == store.pg.held(CID)


async def test_a_connection_shared_as_it_was_is_served_as_its_row(harness):
    _, store, _, _, _ = harness
    record = make_form_record()
    row = record.rewritten({"details": {"since": "the entry"}})
    await hold_older_entry(store.pg, store, record, row)
    await write_sharing(row)
    assert await store.get(CID) == store.pg.held(CID)


async def test_a_write_lost_to_a_peer_leaves_no_older_entry(harness, monkeypatch):
    _, store, _, _, _ = harness
    record = make_form_record()
    await hold_older_entry(store.pg, store, record, record.rewritten({"details": {"since": "the entry"}}))
    put = store.put

    async def put_after_a_peer(*args, **kwargs):
        store.pg.keep(sealed_connection(record.rewritten({"details": {"since": "the read"}})), version=3)
        return await put(*args, **kwargs)

    monkeypatch.setattr(store, "put", put_after_a_peer)
    with pytest.raises(ConcurrentConnectionUpdateError):
        await write_error(CID, "refused")
    assert await store.get(CID) == store.pg.held(CID)


# -- each act decides on the row ---------------------------------------------


async def test_a_connection_its_row_has_revoked_is_removed(harness):
    records, store, _, _, _ = harness
    record = make_oauth_record()
    await hold_older_entry(store.pg, store, record, revoked_record(record.facts(), "revoked"))
    assert await remove_revoked_connection(CID) is True
    assert CID not in records


async def test_a_disconnect_revokes_the_grant_of_the_row(harness, monkeypatch):
    _, store, _, _, _ = harness
    record = make_oauth_record()
    await hold_older_entry(store.pg, store, record, record.rewritten({"refresh_token": SecretStr("rotated")}))
    order = recording_order(monkeypatch, store)
    await disconnect(connection_id=CID)
    assert order == [("revoke", "rotated"), ("delete", CID)]


async def test_a_reconnect_writes_over_the_row(harness):
    records, store, _, _, _ = harness
    record = make_form_record()
    await hold_older_entry(store.pg, store, record, record.rewritten({"details": {"since": "the entry"}}))
    await start_reconnect(connection_id=CID, way=None, fields={"api_key": "k2"}, return_url=None, origin=ORIGIN)
    assert records[CID].details == {"since": "the entry"}
    assert records[CID].config_values["api_key"].get_secret_value() == "k2"


@pytest.mark.usefixtures("mounted")
async def test_an_external_reconnect_hands_its_exchange_the_account_of_the_row(harness):
    _, store, _, _, _ = harness
    way = ConnectorWay(id="page", label="Page", page="/connect", credential=WayCredential(kind="external"))
    install_in_place(make_form_http_descriptor().model_copy(update={"ways": [way]}))
    asked: list[Account | None] = []

    async def exchange(code, extras, values, account):
        asked.append(account)
        return ExternalCredential(access_token=SecretStr("at"), account=Account())

    register_connection_steps("httpsvc", ConnectionSteps(exchange=exchange))
    record = make_form_record(connector_id="httpsvc", enabled_sub_services=["main"], config_values={}).rewritten(
        {"way": "page", "kind": "external"}
    )
    row = record.rewritten({"account_identity": "acct-1", "details": {"since": "the entry"}})
    await hold_older_entry(store.pg, store, record, row)
    started = await start_reconnect(connection_id=CID, way=None, fields={}, return_url=None, origin=ORIGIN)
    assert isinstance(started, StartConnectResult)
    await complete_connect(flow_id=started.flow_id, code="c")
    assert asked == [Account(identity="acct-1", details={"since": "the entry"})]


async def test_the_end_of_a_reconnect_is_refused_to_the_owner_the_row_has_no_more(harness, monkeypatch):
    records, store, flows, _, _ = harness
    access_control = FakeAccessControlPg()
    access_control.add_principal(OWNER)
    access_control.add_principal(BOB)
    install_access_control_on(monkeypatch, access_control)
    record = make_oauth_record()
    row = record.rewritten({"owner": BOB})
    await hold_older_entry(store.pg, store, record, row)

    async def exchange(**kwargs):
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    with bound_caller_identity(OWNER), pytest.raises(RecordOutOfReachError):
        await complete_connect(flow_id=flow.flow_id, code="c")
    assert records[CID] == row


async def test_a_change_of_the_sub_services_writes_over_the_row(harness):
    records, store, _, _, _ = harness
    record = make_oauth_record(enabled_sub_services=["mail"], granted_scopes=["mail.read", "mail.send", "cal.read"])
    await hold_older_entry(store.pg, store, record, record.rewritten({"details": {"since": "the entry"}}))
    await patch_sub_services(connection_id=CID, desired=["mail", "cal"], return_url=None, origin=ORIGIN)
    assert records[CID].details == {"since": "the entry"}
    assert sorted(records[CID].enabled_sub_services) == ["cal", "mail"]


async def test_a_share_replaces_the_shared_connection_as_its_row_has_it(harness, monkeypatch):
    records, store, _, _, _ = harness

    async def display_name(principal: str) -> str:
        return principal

    monkeypatch.setattr(replacement, "principal_display_name", display_name)
    sharer = make_oauth_record(connection_id=CID2, owner=BOB)
    records[CID2] = sharer
    shared = make_oauth_record(visibility="shared")
    await hold_older_entry(store.pg, store, shared, shared.rewritten({"refresh_token": SecretStr("rotated")}))
    order = recording_order(monkeypatch, store)
    assert await write_sharing(sharer.rewritten({"visibility": "shared", "shared_with": "*"})) == CID
    assert order == [("revoke", "rotated"), ("put", CID), ("put", CID2)]
    assert (records[CID].state, records[CID].visibility) == ("revoked", "private")


async def test_a_change_of_owner_moves_the_row(harness):
    records, store, _, _, _ = harness
    record = make_form_record(visibility="shared")
    row = record.rewritten({"details": {"since": "the entry"}})
    await hold_older_entry(store.pg, store, record, row)
    moved = {"owner": BOB, "transferred_by": "admin", "transferred_at": datetime(2026, 12, 2, tzinfo=UTC)}
    await connection_registration().rewrite_owner(OwnerRewrite(name=CID, **moved), row.facts())
    assert records[CID] == row.rewritten(moved)
