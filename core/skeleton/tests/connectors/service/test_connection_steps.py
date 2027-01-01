"""The steps a connector's plugin registered, run inside the acts of a connection.

An ``external`` way's whole flow is here too: its page's address, the values sealed in its state, its completion.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorCardinality,
    ConnectorWay,
    WayCredential,
)
from tai42_contract.connectors.service import ConnectionConflictError, FlowOperation, StartConnectResult
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential, StepRefusal

from tai42_skeleton.connectors.connection_steps import register_connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.redirect import RedirectUriNotAllowedError
from tai42_skeleton.connectors.oauth.state import ExternalFlowState
from tai42_skeleton.connectors.oauth.state import decode as decode_state
from tai42_skeleton.connectors.runtime.resolver import resolved_of
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.disconnect import disconnect
from tai42_skeleton.connectors.service.connection_service.making import StepRefusedError
from tai42_skeleton.connectors.service.connection_service.start import start_connect, start_reconnect
from tai42_skeleton.connectors.token_injection import ManagedAuth, managed_auth_of

from ..conftest import CID, CID2, OWNER, make_form_http_descriptor, make_form_record, make_oauth_record
from .conftest import ORIGIN, _flow, _token_response, install_in_place, recording_order, two_way_descriptor

BOB = "user:bob"


def _connect(way: str = "token", fields: dict[str, str] | None = None, *, connector_id: str = "acme", owner=OWNER):
    return start_connect(
        owner=owner, connector_id=connector_id, way=way, fields=fields or {}, return_url="/c", origin=ORIGIN
    )


def _reconnect(way: str | None = None, fields: dict[str, str] | None = None):
    return start_reconnect(connection_id=CID, way=way, fields=fields or {}, return_url="/c", origin=ORIGIN)


# -- verify ------------------------------------------------------------------


async def test_a_form_connect_and_reconnect_are_verified_and_name_the_account(harness):
    install_in_place(two_way_descriptor())
    asked: list[tuple[str, dict[str, str]]] = []

    async def verify(way, fields):
        asked.append((way, {key: value.get_secret_value() for key, value in fields.items()}))
        return Account(identity="acct-1", details={"plan": fields["token"].get_secret_value()})

    register_connection_steps("acme", ConnectionSteps(verify=verify))
    made = await _connect(fields={"token": "t1"})
    assert isinstance(made, ConnectionRecord)
    assert (made.account_identity, made.details) == ("acct-1", {"plan": "t1"})

    remade = await start_reconnect(
        connection_id=made.connection_id, way=None, fields={"token": "t2"}, return_url=None, origin=ORIGIN
    )
    assert isinstance(remade, ConnectionRecord)
    assert (remade.account_identity, remade.details) == ("acct-1", {"plan": "t2"})
    assert asked == [("token", {"token": "t1"}), ("token", {"token": "t2"})]


async def test_a_verify_refusal_is_said_in_the_service_s_name_and_nothing_is_written(harness):
    _, store, _, events, _ = harness
    install_in_place(two_way_descriptor())

    async def verify(way, fields):
        raise StepRefusal("this token is not valid")

    register_connection_steps("acme", ConnectionSteps(verify=verify))
    with pytest.raises(StepRefusedError, match=r"^Acme: this token is not valid$"):
        await _connect(fields={"token": "t"})
    assert store.puts == []
    assert events["listings"] == []


# -- after_connect -----------------------------------------------------------


async def test_after_connect_adds_to_the_details_of_every_way_s_connection(harness, monkeypatch):
    records, _, flows, _, _ = harness
    install_in_place(two_way_descriptor())
    seen: list[tuple[str, str]] = []

    async def after_connect(connection):
        seen.append((connection.kind, connection.connection_id))
        return {"region": "eu"}

    async def exchange(**kwargs):
        return _token_response()

    register_connection_steps("acme", ConnectionSteps(after_connect=after_connect))
    made = await _connect(fields={"token": "t"})
    assert isinstance(made, ConnectionRecord)
    assert records[made.connection_id].details == {"region": "eu"}

    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=made.connection_id)
    flows[flow.flow_id] = flow
    await complete_connect(flow_id=flow.flow_id, code="c")
    assert records[made.connection_id].details == {"region": "eu"}
    assert seen == [("form", made.connection_id), ("oauth", made.connection_id)]


@pytest.mark.parametrize("operation", [FlowOperation.CONNECT, FlowOperation.RECONNECT])
async def test_an_after_connect_refusal_writes_nothing_and_revokes_the_fresh_grant(harness, monkeypatch, operation):
    records, store, flows, _, _ = harness
    reconnect = operation is FlowOperation.RECONNECT
    held = make_oauth_record()
    if reconnect:
        records[CID] = held

    async def after_connect(connection):
        raise StepRefusal("the account has no workspace")

    async def exchange(**kwargs):
        return _token_response(refresh_token="fresh-rt")

    register_connection_steps("acme", ConnectionSteps(after_connect=after_connect))
    order = recording_order(monkeypatch, store)
    monkeypatch.setattr(oauth_client, "exchange_code", exchange)
    flow = _flow(operation=operation, reconnect_cid=CID if reconnect else None)
    flows[flow.flow_id] = flow
    with pytest.raises(StepRefusedError, match=r"^Acme: the account has no workspace$"):
        await complete_connect(flow_id=flow.flow_id, code="c")
    assert order == [("revoke", "fresh-rt")]
    assert dict(records) == ({CID: held} if reconnect else {})


# -- revoke ------------------------------------------------------------------


@pytest.mark.parametrize(("answer", "vendor_revocation"), [(None, "revoked"), ("skipped", "skipped")])
async def test_a_disconnect_lets_go_of_a_connection_by_the_connector_s_own_step(
    harness, monkeypatch, answer, vendor_revocation
):
    records, store, _, _, _ = harness
    records[CID] = make_form_record(connector_id="acme")
    order = recording_order(monkeypatch, store)

    async def revoke(connection):
        order.append(("step", connection.config_values["api_key"].get_secret_value()))
        return answer

    register_connection_steps("acme", ConnectionSteps(revoke=revoke))
    result = await disconnect(connection_id=CID)
    assert (result.vendor_revocation, result.vendor_status) == (vendor_revocation, None)
    assert order == [("step", "k"), ("delete", CID)]


async def test_a_revoke_step_that_raises_is_a_failed_revocation_and_the_record_goes(harness, caplog):
    records, _, _, _, _ = harness
    records[CID] = make_oauth_record()

    async def revoke(connection):
        raise RuntimeError("the service is down")

    register_connection_steps("acme", ConnectionSteps(revoke=revoke))
    with caplog.at_level(logging.WARNING):
        result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert f"the revoke step of connector acme failed on connection {CID}" in caplog.text
    assert "the service is down" in caplog.text
    assert CID not in records


async def test_a_reconnect_that_leaves_a_grant_runs_no_revoke_step(harness, monkeypatch):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor())
    records[CID] = make_oauth_record()

    async def revoke(connection):
        raise AssertionError("no connection is let go of at a reconnect")

    register_connection_steps("acme", ConnectionSteps(revoke=revoke))
    order = recording_order(monkeypatch, store)
    remade = await _reconnect("token", {"token": "t"})
    assert isinstance(remade, ConnectionRecord)
    assert order == [("put", CID), ("revoke", "refresh-tok"), ("put", CID)]
    assert remade.vendor_revocation == "revoked"


# -- an external way ---------------------------------------------------------


def _install_the_external_way(*, cardinality: ConnectorCardinality = "one") -> None:
    """``httpsvc`` with one ``external`` way of a site and a secret, served by the item of its id."""
    fields = [
        ConfigFieldSpec(key="site", label="Site", target="header", name="X-Site"),
        ConfigFieldSpec(key="key", label="Key", target="header", name="X-Key", secret=True, required=False),
    ]
    way = ConnectorWay(
        id="page", label="Page", page="/connect", credential=WayCredential(kind="external", fields=fields)
    )
    install_in_place(make_form_http_descriptor().model_copy(update={"ways": [way]}), cardinality=cardinality)


def _exchanging(asked: list, answer: ExternalCredential) -> ConnectionSteps:
    async def exchange(code, extras, values, account):
        asked.append((code, dict(extras), {key: value.get_secret_value() for key, value in values.items()}, account))
        return answer

    return ConnectionSteps(exchange=exchange)


async def test_an_external_connect_sends_the_person_to_its_page_and_its_exchange_makes_the_connection(harness, mounted):
    records, _, flows, events, _ = harness
    _install_the_external_way()
    asked: list = []
    end = datetime.now(UTC) + timedelta(hours=1)
    register_connection_steps(
        "httpsvc",
        _exchanging(
            asked,
            ExternalCredential(
                access_token=SecretStr("at"),
                expires_at=end,
                fields={"tenant": SecretStr("t-9")},
                account=Account(identity="acct-1", details={"email": "a@x.test"}),
            ),
        ),
    )
    started = await _connect("page", {"site": "eu", "key": "s3cret"}, connector_id="httpsvc")
    assert isinstance(started, StartConnectResult)
    address = urlparse(started.authorize_url)
    query = parse_qs(address.query)
    assert f"{address.scheme}://{address.netloc}{address.path}" == f"{ORIGIN}/p/httpsvc/connect"
    assert query["operation"] == ["connect"]
    assert decode_state(query["state"][0]).flow_id == started.flow_id
    flow = flows[started.flow_id]
    assert isinstance(flow, ExternalFlowState)
    assert "s3cret" not in flow.model_dump_json()
    assert events["listings"] == []

    result = await complete_connect(flow_id=started.flow_id, code="c-1", extras={"tenant": "t-9"})

    assert asked == [("c-1", {"tenant": "t-9"}, {"site": "eu", "key": "s3cret"}, None)]
    record = records[result.connection_id]
    assert (record.kind, record.way, record.account_identity) == ("external", "page", "acct-1")
    assert (record.details, record.access_token_expires_at) == ({"email": "a@x.test"}, end)
    assert record.access_token is not None
    assert record.access_token.get_secret_value() == "at"
    held = {key: value.get_secret_value() for key, value in record.config_values.items()}
    assert held == {"site": "eu", "key": "s3cret", "tenant": "t-9"}
    assert len(events["listings"]) == 1


async def test_a_field_an_exchange_yields_of_its_own_is_kept_and_not_sent_to_the_server(harness, mounted):
    records, _, _, _, _ = harness
    _install_the_external_way()
    yielded = ExternalCredential(fields={"tenant": SecretStr("t-9")}, account=Account())
    register_connection_steps("httpsvc", _exchanging([], yielded))
    started = await _connect("page", {"site": "eu"}, connector_id="httpsvc")
    assert isinstance(started, StartConnectResult)
    made = (await complete_connect(flow_id=started.flow_id, code="c")).connection_id
    resolved = resolved_of(records[made])
    assert resolved.credential.fields["tenant"].get_secret_value() == "t-9"
    assert managed_auth_of(resolved) == ManagedAuth(connection_id=made, headers={"X-Site": "eu"})


async def test_an_external_reconnect_with_no_field_runs_on_the_record_s_own_values_and_account(harness, mounted):
    records, _, _, _, _ = harness
    _install_the_external_way()
    asked: list = []
    register_connection_steps("httpsvc", _exchanging(asked, ExternalCredential(account=Account(identity="another"))))
    records[CID] = make_form_record(
        connector_id="httpsvc",
        enabled_sub_services=["main"],
        config_values={"site": "eu", "key": "k", "tenant": "t-9"},
    ).rewritten({"way": "page", "kind": "external", "account_identity": "acct-1", "details": {"email": "a@x.test"}})
    started = await _reconnect()
    assert isinstance(started, StartConnectResult)
    assert parse_qs(urlparse(started.authorize_url).query)["operation"] == ["reconnect"]
    await complete_connect(flow_id=started.flow_id, code="c")
    ((_, _, values, account),) = asked
    assert values == {"site": "eu", "key": "k"}
    assert account == Account(identity="acct-1", details={"email": "a@x.test"})
    # The account is the one the connection was made for.
    assert records[CID].account_identity == "acct-1"


async def test_an_exchange_refusal_fails_the_flow_in_the_step_s_words_and_writes_nothing(harness, mounted):
    records, _, _, _, _ = harness
    _install_the_external_way()

    async def exchange(code, extras, values, account):
        raise StepRefusal("the page was closed")

    register_connection_steps("httpsvc", ConnectionSteps(exchange=exchange))
    started = await _connect("page", {"site": "eu"}, connector_id="httpsvc")
    assert isinstance(started, StartConnectResult)
    with pytest.raises(oauth_client.OAuthError, match=r"^the page was closed$"):
        await complete_connect(flow_id=started.flow_id, code="c")
    assert dict(records) == {}


async def test_an_external_connect_from_an_off_list_origin_starts_nothing(harness, mounted):
    _, _, flows, _, _ = harness
    _install_the_external_way()
    register_connection_steps("httpsvc", _exchanging([], ExternalCredential(account=Account())))
    with pytest.raises(RedirectUriNotAllowedError):
        await start_connect(
            owner=OWNER,
            connector_id="httpsvc",
            way="page",
            fields={"site": "eu"},
            return_url=None,
            origin="https://evil.example",
        )
    assert flows == {}


async def test_an_external_way_whose_item_mounts_no_route_starts_nothing(harness, mounted):
    _, _, flows, _, _ = harness
    _install_the_external_way()
    register_connection_steps("httpsvc", _exchanging([], ExternalCredential(account=Account())))
    mounted.pop()
    with pytest.raises(RuntimeError, match="no route of the item httpsvc is mounted"):
        await _connect("page", {"site": "eu"}, connector_id="httpsvc")
    assert flows == {}


# -- one account once on a many connector ------------------------------------


async def test_a_many_connector_s_account_is_connected_once_whoever_holds_it(harness):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor(), cardinality="many")

    async def verify(way, fields):
        return Account(identity=fields["token"].get_secret_value())

    register_connection_steps("acme", ConnectionSteps(verify=verify))
    records[CID2] = make_oauth_record(connection_id=CID2, owner=BOB, single=None)
    with pytest.raises(ConnectionConflictError, match=r"user@acme\.test"):
        await _connect(fields={"token": "user@acme.test"})
    assert store.puts == []
    other = await _connect(fields={"token": "other@acme.test"})
    assert isinstance(other, ConnectionRecord)
    assert (other.account_identity, other.single) == ("other@acme.test", None)


async def test_a_connection_s_own_account_does_not_refuse_its_reconnect(harness):
    records, _, _, _, _ = harness
    install_in_place(two_way_descriptor(), cardinality="many")
    records[CID] = make_oauth_record(single=None)
    remade = await _reconnect("token", {"token": "t"})
    assert isinstance(remade, ConnectionRecord)
    assert remade.account_identity == "user@acme.test"


async def test_an_account_another_write_took_meanwhile_is_the_same_refusal(harness, monkeypatch):
    records, store, _, _, _ = harness
    install_in_place(two_way_descriptor(), cardinality="many")
    records[CID2] = make_oauth_record(connection_id=CID2, owner=BOB, single=None)

    async def verify(way, fields):
        return Account(identity="user@acme.test")

    async def not_seen_yet(connector_id, account_identity):
        return None

    register_connection_steps("acme", ConnectionSteps(verify=verify))
    monkeypatch.setattr(store, "account_connection", not_seen_yet)
    with pytest.raises(ConnectionConflictError, match=r"user@acme\.test"):
        await _connect(fields={"token": "t"})
    assert list(records) == [CID2]


# -- a way behind a setting --------------------------------------------------


async def test_a_way_that_names_a_setting_is_offered_only_while_the_deployment_sets_it(harness, monkeypatch):
    descriptor = two_way_descriptor()
    ways = [way.model_copy(update={"setting": "ACME_TOKENS"}) if way.id == "token" else way for way in descriptor.ways]
    install_in_place(descriptor.model_copy(update={"ways": ways}))
    monkeypatch.delenv("ACME_TOKENS", raising=False)
    with pytest.raises(ValueError, match=r"^token is not a way of connector acme$"):
        await _connect(fields={"token": "t"})
    monkeypatch.setenv("ACME_TOKENS", "on")
    assert isinstance(await _connect(fields={"token": "t"}), ConnectionRecord)
