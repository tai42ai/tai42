"""Begin a connection under exactly one way: start_connect and start_reconnect."""

from __future__ import annotations

import logging

import pytest
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorNoun,
    ConnectorWay,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.service import ConnectionConflictError, StartConnectResult

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.oauth.state import FlowOperation
from tai42_skeleton.connectors.oauth.state import decode as decode_state
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import start_connect, start_reconnect

from ..conftest import (
    CID,
    OWNER,
    form_way,
    make_form_http_descriptor,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from .conftest import (
    ORIGIN,
    PURGE_LOGGER,
    assert_one_purge_warning,
    hold_the_private_slot,
    install_in_place,
    recording_order,
    two_way_descriptor,
    without_its_sign_in,
)


def _connect(connector_id: str = "acme", *, way: str = "signin", fields: dict[str, str] | None = None, **kw):
    return start_connect(
        owner=kw.pop("owner", OWNER),
        connector_id=connector_id,
        way=way,
        fields=fields or {},
        return_url=kw.pop("return_url", "/connections"),
        origin=kw.pop("origin", ORIGIN),
        ask=kw.pop("ask", None),
    )


def _reconnect(
    *, way: str | None = None, fields: dict[str, str] | None = None, origin: str = ORIGIN, ask: str | None = None
):
    return start_reconnect(
        connection_id=CID, way=way, fields=fields or {}, return_url="/connections", origin=origin, ask=ask
    )


async def test_start_connect_refuses_a_connector_out_of_the_owner_s_reach(harness):
    with pytest.raises(ConnectorOutOfReachError, match="connector nope is not yours or does not exist"):
        await _connect("nope")


async def test_start_connect_oauth_returns_authorize_url_and_records_the_way(harness):
    _, _, _, flows, events, _ = harness
    result = await _connect()
    assert isinstance(result, StartConnectResult)
    assert "acme.test/authorize" in result.authorize_url
    assert events["state_put"] == [result.flow_id]
    flow = flows[result.flow_id]
    assert (flow.way, flow.owner, flow.operation) == ("signin", OWNER, FlowOperation.CONNECT)
    assert flow.enabled_sub_services == ["cal", "mail"]
    assert flow.ask is None
    # An oauth way's start lists nothing: its return does.
    assert events["listings"] == []


async def test_an_oauth_way_s_connect_and_reconnect_carry_the_ask_to_their_completion(harness):
    _, records, _, flows, _, _ = harness
    connected = await _connect(ask="a1")
    assert isinstance(connected, StartConnectResult)
    assert flows[connected.flow_id].ask == "a1"
    records[CID] = make_oauth_record(enabled_sub_services=["mail", "cal"])
    reconnected = await _reconnect(ask="a2")
    assert isinstance(reconnected, StartConnectResult)
    assert flows[reconnected.flow_id].ask == "a2"


async def test_start_connect_signs_origin_into_recoverable_state(harness):
    result = await _connect()
    assert isinstance(result, StartConnectResult)
    state_param = oauth_client.httpx.URL(result.authorize_url).params["state"]
    decoded = decode_state(state_param)
    assert decoded.origin == ORIGIN
    assert decoded.flow_id == result.flow_id


async def test_start_connect_refuses_a_field_on_an_oauth_way(harness):
    with pytest.raises(ValueError, match="x is not a field of way signin"):
        await _connect(fields={"x": "y"})


async def test_start_connect_form_way_stores_the_connection_at_once(harness):
    _, records, store, _, events, _ = harness
    record = await _connect("widgets", way="key", fields={"api_key": "k"})
    assert isinstance(record, ConnectionRecord)
    assert records[record.connection_id] == record
    assert (record.connector_display_name, record.account_identity, record.details) == ("Widgets", None, {})
    assert record.single is True
    assert (record.way, record.kind, record.owner, record.visibility) == ("key", "form", OWNER, "private")
    assert record.config_values["api_key"].get_secret_value() == "k"
    assert record.credential_written_at == record.created_at
    assert store.puts == [(record.connection_id, True)]
    assert events["state_put"] == []
    # The form way's store is the connect's completion: its entries are listed with the record.
    assert events["listings"] == [(["widgets"], record.connection_id, None)]


async def test_start_connect_form_way_validates_its_fields_whole(harness):
    _, _, store, _, _, _ = harness
    with pytest.raises(ValueError, match="api_key is required"):
        await _connect("widgets", way="key")
    with pytest.raises(ValueError, match="other is not a field of way key"):
        await _connect("widgets", way="key", fields={"api_key": "k", "other": "v"})
    assert store.puts == []


async def test_start_connect_names_one_of_two_ways(harness):
    install_in_place(two_way_descriptor())
    record = await _connect(way="token", fields={"token": "t"})
    assert isinstance(record, ConnectionRecord)
    assert (record.way, record.kind) == ("token", "form")
    result = await _connect(way="signin", owner="user:bob")
    assert isinstance(result, StartConnectResult)


async def test_start_connect_refuses_a_way_the_connector_does_not_offer(harness):
    install_in_place(two_way_descriptor())
    with pytest.raises(ValueError, match=r"^nope is not a way of connector acme$"):
        await _connect(way="nope")


@pytest.mark.parametrize("way", ["signin", "token"])
async def test_a_second_private_connection_of_a_one_connector_is_refused_before_anything_starts(harness, way):
    _, records, store, _, events, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_oauth_record()
    with pytest.raises(ConnectionConflictError, match=r"^you already have a connection for Acme: reconnect it$"):
        await _connect(way=way, fields={"token": "t"} if way == "token" else None)
    assert events["state_put"] == []
    assert store.puts == []


async def test_the_second_connection_s_refusal_names_the_connector_s_own_noun(harness):
    _, records, _, _, _, _ = harness
    noun = ConnectorNoun(one="mailbox", many="mailboxes")
    install_in_place(make_oauth_descriptor().model_copy(update={"noun": noun}))
    records[CID] = make_oauth_record()
    with pytest.raises(ConnectionConflictError, match=r"^you already have a mailbox for Acme: reconnect it$"):
        await _connect()


async def test_the_connect_s_pre_check_decrypts_nothing(harness, monkeypatch):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()

    def _no_decrypt(*_args, **_kwargs):
        raise AssertionError("the connect's pre-check decrypted a record")

    monkeypatch.setattr(crypto, "decrypt", _no_decrypt)
    with pytest.raises(ConnectionConflictError):
        await _connect()


@pytest.mark.parametrize(
    "held",
    [
        make_oauth_record(visibility="shared"),
        make_oauth_record(state="revoked", single=False),
        make_oauth_record(owner="user:bob"),
    ],
    ids=["their-shared-one", "one-that-holds-no-slot", "another-person-s"],
)
async def test_a_connect_goes_on_beside_a_connection_that_does_not_hold_the_owner_s_private_slot(harness, held):
    _, records, _, _, events, _ = harness
    records[CID] = held
    assert isinstance(await _connect(), StartConnectResult)
    assert len(events["state_put"]) == 1


async def test_a_connect_beside_the_owner_s_lapsed_connection_purges_it(harness, monkeypatch, caplog):
    _, records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    hold_the_private_slot(store, records, make_oauth_record(), lapsed=True)
    order = recording_order(monkeypatch, store)
    with caplog.at_level(logging.WARNING, logger=PURGE_LOGGER):
        record = await _connect(way="token", fields={"token": "t"})
    assert isinstance(record, ConnectionRecord)
    assert order == [("delete", CID), ("revoke", "refresh-tok"), ("put", record.connection_id)]
    assert list(records) == [record.connection_id]
    assert_one_purge_warning(caplog, CID, "acme", "success")


async def test_a_connect_drops_the_empty_value_of_a_field_that_is_not_required(harness):
    fields = [
        ConfigFieldSpec(key="token", label="Token", target="header", secret=True),
        ConfigFieldSpec(key="region", label="Region", target="header", name="X-Region", required=False),
    ]
    install_in_place(make_form_http_descriptor().model_copy(update={"ways": [form_way(fields)]}))
    record = await _connect("httpsvc", way="key", fields={"token": "t", "region": ""})
    assert isinstance(record, ConnectionRecord)
    assert set(record.config_values) == {"token"}


def _open_descriptor():
    """``httpsvc`` with one ``none`` way."""
    way = ConnectorWay(id="open", label="Open", credential=WayCredential(kind="none"))
    return make_form_http_descriptor().model_copy(update={"ways": [way]})


async def test_a_way_that_needs_nothing_connects_and_reconnects_at_once(harness):
    _, records, _, _, _, _ = harness
    install_in_place(_open_descriptor())
    record = await _connect("httpsvc", way="open")
    assert isinstance(record, ConnectionRecord)
    assert record.credential_written_at == record.created_at
    assert (record.kind, record.config_values, record.access_token) == ("none", {}, None)
    remade = await start_reconnect(
        connection_id=record.connection_id, way=None, fields={}, return_url=None, origin=ORIGIN
    )
    assert isinstance(remade, ConnectionRecord)
    assert remade.credential_written_at > record.credential_written_at
    assert remade.created_at == record.created_at
    assert records[record.connection_id] == remade


async def test_a_way_that_needs_nothing_takes_no_fields(harness):
    install_in_place(_open_descriptor())
    with pytest.raises(ValueError, match=r"^way open takes no fields$"):
        await _connect("httpsvc", way="open", fields={"token": "t"})


async def test_start_connect_a_second_private_connection_of_a_many_connector_goes_on(harness):
    _, records, _, _, _, _ = harness
    install_in_place(make_form_stdio_descriptor(), cardinality="many")
    records[CID] = make_form_record(single=None)
    record = await _connect("widgets", way="key", fields={"api_key": "k2"})
    assert isinstance(record, ConnectionRecord)
    assert record.single is None


async def test_start_connect_form_way_ignores_off_list_origin(harness):
    record = await _connect("widgets", way="key", fields={"api_key": "k"}, origin="https://evil.com")
    assert isinstance(record, ConnectionRecord)


async def test_start_connect_rejects_off_list_origin(harness):
    _, _, _, _, events, _ = harness
    with pytest.raises(oauth_client.RedirectUriNotAllowedError):
        await _connect(origin="https://evil.com")
    assert events["state_put"] == []


async def test_start_connect_form_way_refuses_unlaunchable_sub_service_before_saving(harness):
    _, _, store, _, _, _ = harness
    install_in_place(make_form_stdio_descriptor().model_copy(update={"pkg_version": "-evil"}))
    with pytest.raises(ValueError, match="pkg_version"):
        await _connect("widgets", way="key", fields={"api_key": "k"})
    assert store.puts == []


def _unlaunchable_oauth_descriptor():
    """The OAuth connector with its ``mail`` sub-service pkg-launched under a flag-like ``pkg_version``."""
    return make_oauth_descriptor().model_copy(
        update={
            "pkg_manager": "uvx",
            "pkg_version": "-evil",
            "sub_services": {
                "mail": SubServiceDescriptor(
                    id="mail", display_name="Mail", scopes=["mail.read"], entry_point="tai-mcp-mail"
                ),
            },
        }
    )


async def test_start_connect_oauth_refuses_unlaunchable_sub_service_before_consent(harness):
    _, _, _, _, events, _ = harness
    install_in_place(_unlaunchable_oauth_descriptor())
    with pytest.raises(ValueError, match="pkg_version"):
        await _connect()
    assert events["state_put"] == []


async def test_start_reconnect_reruns_the_recorded_oauth_way(harness):
    _, records, _, flows, _, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail", "cal"])
    result = await _reconnect()
    assert isinstance(result, StartConnectResult)
    flow = flows[result.flow_id]
    assert (flow.way, flow.operation, flow.reconnect_connection_id) == ("signin", FlowOperation.RECONNECT, CID)
    # The connection's own enabled sub-services are read again at the completion.
    assert flow.enabled_sub_services == []
    assert set(flow.requested_scopes) == {"mail.read", "mail.send", "cal.read"}


async def test_start_reconnect_reruns_the_recorded_form_way_with_new_values(harness):
    _, records, store, _, events, _ = harness
    records[CID] = make_form_record()
    remade = await _reconnect(fields={"api_key": "k2"})
    assert isinstance(remade, ConnectionRecord)
    assert remade.connection_id == CID
    assert remade.config_values["api_key"].get_secret_value() == "k2"
    assert store.puts == [(CID, False)]
    assert events["listings"] == [(["widgets"], CID, None)]


async def test_start_reconnect_validates_the_way_fields_whole(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_form_record()
    with pytest.raises(ValueError, match="api_key is required"):
        await _reconnect()


async def test_start_reconnect_remakes_an_oauth_connection_under_a_form_way(harness, monkeypatch):
    """The grant the record leaves is revoked at the vendor once written over; id, owner and visibility are kept."""
    _, records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_oauth_record(visibility="shared")
    order = recording_order(monkeypatch, store)
    remade = await _reconnect(way="token", fields={"token": "t"})
    assert isinstance(remade, ConnectionRecord)
    assert order == [("put", CID), ("revoke", "refresh-tok"), ("put", CID)]
    assert (remade.connection_id, remade.owner, remade.visibility) == (CID, OWNER, "shared")
    assert (remade.way, remade.kind, remade.access_token, remade.refresh_token) == ("token", "form", None, None)
    assert remade.vendor_revocation == "revoked"
    # The account is the one the connection was made for, whatever credential it holds now.
    assert remade.account_identity == "user@acme.test"


async def test_start_reconnect_remakes_a_form_connection_under_the_oauth_way(harness):
    _, records, _, flows, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_form_record(connector_id="acme", enabled_sub_services=["mail"]).rewritten({"way": "token"})
    result = await _reconnect(way="signin")
    assert isinstance(result, StartConnectResult)
    assert flows[result.flow_id].way == "signin"


async def test_a_connection_whose_sign_in_the_connector_no_longer_offers_is_remade_under_the_offered_way(
    harness, monkeypatch, caplog
):
    """Its grant cannot be revoked at a sign-in that is gone: ``failed``, the cause logged."""
    _, records, _, _, _, _ = harness
    install_in_place(without_its_sign_in())
    records[CID] = make_oauth_record()
    with caplog.at_level(logging.WARNING):
        remade = await _reconnect(way="token", fields={"token": "t"})
    assert isinstance(remade, ConnectionRecord)
    assert (remade.kind, remade.state, remade.vendor_revocation) == ("form", "connected", "failed")
    assert f"not revoking the grant of connection {CID}" in caplog.text


async def test_start_reconnect_refuses_a_way_the_connector_does_not_declare(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()
    with pytest.raises(ValueError, match=r"^token is not a way of connector acme$"):
        await _reconnect(way="token", fields={"token": "t"})


async def test_start_reconnect_refuses_unlaunchable_sub_service_before_consent(harness):
    _, records, _, _, events, _ = harness
    install_in_place(_unlaunchable_oauth_descriptor())
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    with pytest.raises(ValueError, match="pkg_version"):
        await _reconnect()
    assert events["state_put"] == []


async def test_start_reconnect_of_a_connector_no_longer_installed_is_out_of_reach(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()
    registry.reset_registry()
    with pytest.raises(ConnectorOutOfReachError):
        await _reconnect()


async def test_start_reconnect_rejects_off_list_origin(harness):
    _, records, store, _, events, _ = harness
    records[CID] = make_oauth_record()
    with pytest.raises(oauth_client.RedirectUriNotAllowedError):
        await _reconnect(origin="https://evil.com")
    assert store.puts == []
    assert events["state_put"] == []
