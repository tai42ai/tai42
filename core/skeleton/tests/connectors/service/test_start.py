"""Begin a connection under exactly one way: start_connect and start_reconnect."""

from __future__ import annotations

import uuid

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import SubServiceDescriptor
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
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from .conftest import ORIGIN, install_in_place, recording_order, two_way_descriptor


def _connect(connector_id: str = "acme", *, way: str | None = None, fields: dict[str, str] | None = None, **kw):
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


async def test_start_connect_refuses_a_connector_no_installed_item_ships(harness):
    with pytest.raises(ValueError, match="connector nope is not installed"):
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
    _, _, store, _, events, _ = harness
    record = await _connect("widgets", fields={"api_key": "k"})
    assert isinstance(record, ConnectionRecord)
    assert (record.way, record.kind, record.owner, record.visibility) == ("key", "form", OWNER, "private")
    assert record.config_values["api_key"].get_secret_value() == "k"
    assert store.puts == [(record.connection_id, True)]
    assert events["state_put"] == []
    # The form way's store is the connect's completion: its entries are listed with the record.
    assert events["listings"] == [(["widgets_search"], record.connection_id, None)]


async def test_start_connect_form_way_validates_its_fields_whole(harness):
    _, _, store, _, _, _ = harness
    with pytest.raises(ValueError, match="api_key is required"):
        await _connect("widgets")
    with pytest.raises(ValueError, match="other is not a field of way key"):
        await _connect("widgets", fields={"api_key": "k", "other": "v"})
    assert store.puts == []


async def test_start_connect_names_one_of_two_ways(harness):
    install_in_place(two_way_descriptor())
    record = await _connect(way="token", fields={"token": "t"})
    assert isinstance(record, ConnectionRecord)
    assert (record.way, record.kind) == ("token", "form")
    result = await _connect(way="signin", owner="user:bob")
    assert isinstance(result, StartConnectResult)


async def test_start_connect_refuses_no_way_named_where_two_are_declared(harness):
    install_in_place(two_way_descriptor())
    with pytest.raises(ValueError, match="declares 2 ways; name one in way"):
        await _connect()
    with pytest.raises(ValueError, match="connector acme declares no way nope"):
        await _connect(way="nope")


async def test_start_connect_refuses_a_second_private_connection_of_a_one_connector(harness):
    _, records, _, _, events, _ = harness
    records[CID] = make_oauth_record()
    with pytest.raises(ConnectionConflictError):
        await _connect()
    assert events["state_put"] == []


async def test_the_connects_pre_check_reads_the_owners_rows_of_the_connector_and_decrypts_nothing(harness, monkeypatch):
    _, records, store, _, events, _ = harness
    records[CID] = make_oauth_record()
    for other in ("user:bob", "user:carol"):
        cid = str(uuid.uuid4())
        records[cid] = make_oauth_record(connection_id=cid, owner=other)

    def _no_decrypt(*_args, **_kwargs):
        raise AssertionError("the connect's pre-check decrypted a record")

    monkeypatch.setattr(crypto, "decrypt", _no_decrypt)
    with pytest.raises(ConnectionConflictError):
        await _connect()
    assert store.usable_reads == [("acme", OWNER)]
    assert events["state_put"] == []


async def test_the_connects_pre_check_passes_on_the_owners_shared_record_alone(harness):
    _, records, store, _, events, _ = harness
    records[CID] = make_oauth_record(visibility="shared")
    result = await _connect()
    assert isinstance(result, StartConnectResult)
    assert store.usable_reads == [("acme", OWNER)]
    assert len(events["state_put"]) == 1


async def test_start_connect_a_second_private_connection_of_a_many_connector_goes_on(harness):
    _, records, _, _, _, _ = harness
    install_in_place(make_form_stdio_descriptor(), cardinality="many")
    records[CID] = make_form_record()
    record = await _connect("widgets", fields={"api_key": "k2"})
    assert isinstance(record, ConnectionRecord)


async def test_start_connect_form_way_ignores_off_list_origin(harness):
    record = await _connect("widgets", fields={"api_key": "k"}, origin="https://evil.com")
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
        await _connect("widgets", fields={"api_key": "k"})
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
    assert flow.enabled_sub_services == ["mail", "cal"]


async def test_start_reconnect_reruns_the_recorded_form_way_with_new_values(harness):
    _, records, store, _, events, _ = harness
    records[CID] = make_form_record()
    remade = await _reconnect(fields={"api_key": "k2"})
    assert isinstance(remade, ConnectionRecord)
    assert remade.connection_id == CID
    assert remade.config_values["api_key"].get_secret_value() == "k2"
    assert store.puts == [(CID, False)]
    assert events["listings"] == [([f"widgets_{sub}" for sub in remade.enabled_sub_services], CID, None)]


async def test_start_reconnect_validates_the_way_fields_whole(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_form_record()
    with pytest.raises(ValueError, match="api_key is required"):
        await _reconnect()


async def test_start_reconnect_remakes_an_oauth_connection_under_a_form_way(harness, monkeypatch):
    """The grant the record leaves is revoked at the vendor first; id, owner and visibility are kept."""
    _, records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_oauth_record(visibility="shared")
    order = recording_order(monkeypatch, store)
    remade = await _reconnect(way="token", fields={"token": "t"})
    assert isinstance(remade, ConnectionRecord)
    assert order == [("revoke", "refresh-tok"), ("put", CID)]
    assert (remade.connection_id, remade.owner, remade.visibility) == (CID, OWNER, "shared")
    assert (remade.way, remade.kind, remade.access_token, remade.refresh_token) == ("token", "form", None, None)
    assert remade.vendor_revocation == "revoked"


async def test_start_reconnect_remakes_a_form_connection_under_the_oauth_way(harness):
    _, records, _, flows, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_form_record(connector_id="acme", enabled_sub_services=["mail"]).model_copy(
        update={"way": "token", "config_values": {}}
    )
    result = await _reconnect(way="signin")
    assert isinstance(result, StartConnectResult)
    assert flows[result.flow_id].way == "signin"


async def test_start_reconnect_refuses_a_way_the_connector_does_not_declare(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()
    with pytest.raises(ValueError, match="connector acme declares no way token"):
        await _reconnect(way="token", fields={"token": "t"})


async def test_start_reconnect_refuses_unlaunchable_sub_service_before_consent(harness):
    _, records, _, _, events, _ = harness
    install_in_place(_unlaunchable_oauth_descriptor())
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    with pytest.raises(ValueError, match="pkg_version"):
        await _reconnect()
    assert events["state_put"] == []


async def test_start_reconnect_of_a_connector_no_longer_installed_is_a_value_error(harness):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()
    registry.reset_registry()
    with pytest.raises(ValueError, match="connector acme is not installed"):
        await _reconnect()


async def test_start_reconnect_rejects_off_list_origin(harness):
    _, records, store, _, events, _ = harness
    records[CID] = make_oauth_record()
    with pytest.raises(oauth_client.RedirectUriNotAllowedError):
        await _reconnect(origin="https://evil.com")
    assert store.puts == []
    assert events["state_put"] == []
