"""Finish a connection from the OAuth callback: fresh connect, reconnect/toggle token
replacement, the re-make of a form connection under the oauth way, and the post-exchange
failure revoke policy."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectAsk
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.models import ConnectAskOutcome, ConnectionRecord
from tai42_contract.connectors.service import (
    CompleteConnectResult,
    ConnectionConflictError,
    FlowOperation,
    StartConnectResult,
)
from tai42_contract.ownership import OwnerEndedError, RecordOutOfReachError

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.ops import BindListedMcps
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors import connect_ask_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import complete as complete_module
from tai42_skeleton.connectors.service.connection_service import connect_ask as connect_ask_module
from tai42_skeleton.connectors.service.connection_service import listing, making
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.persist import ConcurrentConnectionUpdateError
from tai42_skeleton.connectors.service.connection_service.start import start_reconnect
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_record_with_blob
from tai42_skeleton.operations import _broadcast
from tai42_skeleton.operations._broadcast import FleetBroadcastError

from ..._fakes.bus import FakeBus
from ..._fakes.caller_identity import bound_caller_identity, caller_identity
from ...access_control.conftest import (
    PRINCIPALS_READ_SQL,
    RECORD_LOCK_SQL,
    SHARE_LOCK_SQL,
    UNLANDED_TRANSFERS_SQL,
    FakeAccessControlPg,
    install_access_control_on,
)
from ..conftest import CID, CID2, OWNER, make_form_record, make_oauth_record
from .conftest import ORIGIN, REDIRECT, _flow, _token_response


async def _exchange_ok(**kwargs):
    return _token_response()


async def test_complete_connect_unknown_flow(harness, monkeypatch):
    with pytest.raises(oauth_client.OAuthError, match=r"^this sign-in is no longer valid: start again$"):
        await complete_connect(flow_id="no-such", code="c")


async def test_complete_connect_creates_the_record_of_the_flow_way_and_owner(harness, monkeypatch):
    records, store, flows, _, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    result = await complete_connect(flow_id=flow.flow_id, code="auth")
    assert isinstance(result, CompleteConnectResult)
    assert result.operation == FlowOperation.CONNECT
    assert store.puts == [(result.connection_id, True)]
    record = records[result.connection_id]
    assert (record.owner, record.way, record.kind, record.state) == (OWNER, "signin", "oauth", "connected")
    assert record.enabled_sub_services == ["mail"]


async def test_complete_connect_refuses_a_second_private_connection_and_revokes_the_fresh_grant(harness, monkeypatch):
    """Two flows of one owner both pass start_connect; the slot refuses the loser at completion."""
    records, _, flows, _, _ = harness
    records[CID2] = make_oauth_record(connection_id=CID2)
    flow = _flow()
    flows[flow.flow_id] = flow
    revoked: list[str] = []

    async def fresh(**kwargs):
        return _token_response(refresh_token="fresh-rt")

    async def fake_revoke(*, descriptor, resolved, client, token):
        revoked.append(token)
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "exchange_code", fresh)
    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    with pytest.raises(ConnectionConflictError, match=r"^you already have a connection for Acme: reconnect it$"):
        await complete_connect(flow_id=flow.flow_id, code="auth")
    assert revoked == ["fresh-rt"]


async def test_require_refresh_token_true_for_connect_false_for_reconnect(harness, monkeypatch):
    """A fresh CONNECT demands the provider return a refresh_token; a RECONNECT /
    TOGGLE inherits the existing one, so the exchange must NOT require it."""
    records, _store, flows, _events, _ = harness
    seen: list[bool] = []

    async def fake_exchange(**kwargs):
        seen.append(kwargs["require_refresh_token"])
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)

    connect_flow = _flow(operation=FlowOperation.CONNECT)
    flows[connect_flow.flow_id] = connect_flow
    await complete_connect(flow_id=connect_flow.flow_id, code="auth")
    assert seen == [True]

    records[CID] = make_oauth_record(owner="user:bob")
    reconnect_flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[reconnect_flow.flow_id] = reconnect_flow
    await complete_connect(flow_id=reconnect_flow.flow_id, code="auth")
    assert seen == [True, False]


def _completing(monkeypatch, outcome: ConnectAskOutcome) -> list[tuple[ConnectionRecord, str | None]]:
    """Each connect-ask completion the flow's end asked for: the record as written and the flow's ask."""
    asked: list[tuple[ConnectionRecord, str | None]] = []

    async def complete_connect_ask(record: ConnectionRecord, ask_id: str | None) -> ConnectAskOutcome:
        asked.append((record, ask_id))
        return outcome

    monkeypatch.setattr(complete_module, "complete_connect_ask", complete_connect_ask)
    return asked


@pytest.mark.parametrize("operation", [FlowOperation.CONNECT, FlowOperation.RECONNECT])
async def test_the_sign_in_s_end_completes_the_flow_s_ask_with_the_record_as_written(harness, monkeypatch, operation):
    records, _store, flows, _events, _ = harness
    if operation is FlowOperation.RECONNECT:
        records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    flow = _flow(operation=operation, reconnect_cid=CID if operation is FlowOperation.RECONNECT else None)
    flow.ask = "a1"
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    asked = _completing(monkeypatch, ConnectAskOutcome(ask_held="bind it first"))
    result = await complete_connect(flow_id=flow.flow_id, code="auth")
    assert [(record.connection_id, ask) for record, ask in asked] == [(result.connection_id, "a1")]
    assert asked[0][0] == records[result.connection_id]
    assert result.ask_outcome == ConnectAskOutcome(ask_held="bind it first")


async def test_a_sign_in_whose_start_named_no_ask_completes_none(harness, monkeypatch):
    _records, _store, flows, _events, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    asked = _completing(monkeypatch, ConnectAskOutcome())
    result = await complete_connect(flow_id=flow.flow_id, code="auth")
    assert [ask for _record, ask in asked] == [None]
    assert result.ask_outcome == ConnectAskOutcome()


async def test_a_sign_in_completed_under_another_identity_completes_its_ask_as_the_flow_s_principal(
    harness, monkeypatch
):
    _records, _store, flows, _events, _ = harness
    flow = _flow()
    flow.ask = "a1"
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    acting: list[tuple[str, str | None]] = []

    async def rebuilt(principal: str) -> CallerIdentity:
        return caller_identity(principal)

    async def read(ask_id: str, connector_id: str) -> ConnectAsk:
        acting.append(("read", acting_principal()))
        return ConnectAsk(ask_id=ask_id, session_id="s-1", addressee=OWNER)

    async def step(record: ConnectionRecord, ask: ConnectAsk) -> None:
        acting.append(("step", acting_principal()))

    async def answer(ask_id: str, answer: Any) -> dict:
        acting.append(("answer", acting_principal()))
        return {}

    monkeypatch.setattr(connect_ask_module, "rebuild_execution_identity", rebuilt)
    monkeypatch.setattr(connect_ask_module, "read_connect_ask", read)
    monkeypatch.setattr(connect_ask_module, "answer_open_interaction", answer)
    with connect_ask_steps.registrations_fresh(), bound_caller_identity("user:bob"):
        connect_ask_steps.register_connect_ask_step(step)
        result = await complete_connect(flow_id=flow.flow_id, code="auth")
    assert acting == [("read", OWNER), ("step", OWNER), ("answer", OWNER)]
    assert result.ask_outcome == ConnectAskOutcome(ask="a1")


async def test_a_reconnect_s_completion_replaces_the_tokens_and_keeps_the_enabled_sub_services(harness, monkeypatch):
    records, _store, flows, _events, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["cal"], state="revoked")
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flow.enabled_sub_services = []
    flows[flow.flow_id] = flow

    async def fake_exchange(**kwargs):
        return _token_response(access_token="new-at", granted_scopes=["cal.read"])

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)
    result = await complete_connect(flow_id=flow.flow_id, code="auth")
    assert result.connection_id == CID
    updated = records[CID]
    assert updated.access_token is not None
    assert updated.access_token.get_secret_value() == "new-at"
    assert updated.enabled_sub_services == ["cal"]
    assert updated.state == "connected"


async def test_a_reconnect_under_the_oauth_way_remakes_a_form_connection(harness, monkeypatch):
    """The form record takes the oauth way, kind and grant, its values gone; id, owner, visibility kept."""
    records, _store, flows, _events, _ = harness
    records[CID] = make_form_record(connector_id="acme", visibility="shared", enabled_sub_services=["mail"]).rewritten(
        {"way": "token"}
    )
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    await complete_connect(flow_id=flow.flow_id, code="auth")
    remade = records[CID]
    assert (remade.connection_id, remade.owner, remade.visibility) == (CID, OWNER, "shared")
    assert (remade.way, remade.kind, remade.config_values) == ("signin", "oauth", {})
    assert remade.refresh_token is not None
    assert remade.grant is not None


async def test_reconnect_clears_refresh_cooldown(harness, monkeypatch):
    records, _store, flows, _events, _ = harness
    cleared: list[str] = []

    async def fake_clear(cid):
        cleared.append(cid)

    monkeypatch.setattr(making, "clear_refresh_cooldown", fake_clear)
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    await complete_connect(flow_id=flow.flow_id, code="auth")
    assert cleared == [CID]


async def test_complete_connect_revalidates_redirect_uri(harness, monkeypatch):
    """The stored redirect_uri is re-validated against the allow-list at token
    exchange, so a value that fell off the allow-list since authorize-start is
    rejected before any code is exchanged."""
    _, _, flows, _, _ = harness
    flow = _flow(redirect_uri="https://evil.example.net/oauth-bridge.html")
    flows[flow.flow_id] = flow

    async def fake_exchange(**kwargs):
        raise AssertionError("must not exchange against an off-list redirect_uri")

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)
    with pytest.raises(oauth_client.RedirectUriNotAllowedError):
        await complete_connect(flow_id=flow.flow_id, code="auth")


async def test_complete_connect_uses_stored_redirect_uri(harness, monkeypatch):
    """The exchange re-sends the flow-state redirect_uri byte-identically, never a
    value recomputed from the completion request."""
    _, _, flows, _, _ = harness
    flow = _flow(redirect_uri=REDIRECT)
    flows[flow.flow_id] = flow
    seen: dict[str, str] = {}

    async def fake_exchange(**kwargs):
        seen["redirect_uri"] = kwargs["redirect_uri"]
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)
    await complete_connect(flow_id=flow.flow_id, code="auth")
    assert seen["redirect_uri"] == REDIRECT


async def test_complete_connect_reconnect_without_cid_raises(harness, monkeypatch):
    _, _, flows, _, _ = harness
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=None)
    flows[flow.flow_id] = flow

    async def fake_exchange(**kwargs):
        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)
    with pytest.raises(oauth_client.OAuthError, match="requires reconnect_connection_id"):
        await complete_connect(flow_id=flow.flow_id, code="auth")


async def test_a_completion_whose_connector_was_uninstalled_since_its_start_is_out_of_the_owner_s_reach(harness):
    _, _, flows, _, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    registry.reset_registry()
    with pytest.raises(ConnectorOutOfReachError, match="connector acme is not yours or does not exist"):
        await complete_connect(flow_id=flow.flow_id, code="auth")


async def test_reconnect_cas_miss_does_not_revoke(harness, monkeypatch):
    """A reconnect completion that loses the CAS wrote nothing; the surviving
    connection keeps its (possibly shared, non-rotating) refresh token, so the
    reconnect path must NOT revoke — that would kill a live connection."""
    records, store, flows, _, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flow.enabled_sub_services = ["mail"]
    flows[flow.flow_id] = flow

    orig_load = load_record_with_blob

    async def racing_load(cid, **kwargs):
        rec, blob = await orig_load(cid, **kwargs)
        store.blobs[cid] = b"rotated-by-peer"  # a peer writes between our load and persist
        return rec, blob

    monkeypatch.setattr(making, "load_record_with_blob", racing_load)

    revoked: list[str] = []

    async def fake_revoke(*, descriptor, resolved, client, token):
        revoked.append(token)
        return oauth_client.RevokeOutcome(outcome="success")

    async def fake_exchange(**kwargs):
        return _token_response(access_token="new-at")

    monkeypatch.setattr(oauth_client, "exchange_code", fake_exchange)
    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    with pytest.raises(ConcurrentConnectionUpdateError):
        await complete_connect(flow_id=flow.flow_id, code="auth")
    assert revoked == []


# -- each completion lists the connection's entries with it, then binds the listed ones fleet-wide --------


class _ActAdmin:
    """The admin facet's act listing and bind: records what it is asked for (the bind failing on ``error``)."""

    def __init__(self, error: Exception | None = None) -> None:
        self.listed: list[tuple[list[str], str, str | None]] = []
        self.bound: list[list[str]] = []
        self.error = error

    async def list_entries_with_connection(
        self, titles: list[str], connection_id: str, principal: str | None
    ) -> list[str]:
        self.listed.append((list(titles), connection_id, principal))
        return list(titles)

    async def bind_listed_mcps(self, titles: list[str]) -> list[dict[str, Any]]:
        self.bound.append(list(titles))
        if self.error is not None:
            raise self.error
        return [{"title": t, "status": "ok"} for t in titles]


def _real_broadcast(monkeypatch, admin: _ActAdmin) -> FakeBus:
    bus = FakeBus(remotes=["serve-sibling"])
    monkeypatch.setattr(instance.app, "_bus", bus)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(admin=admin))
    monkeypatch.setattr(listing, "broadcast", _broadcast.broadcast)
    return bus


def _reconnect_flow(flows, enabled: list[str]):
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flow.enabled_sub_services = enabled
    flows[flow.flow_id] = flow
    return flow


async def _new_tokens(**kwargs):
    return _token_response(access_token="new-at")


def _as(principal: str):
    return execution_identity_scope(CallerIdentity(user_id=principal, principal=principal, key_fingerprint=""))


async def test_a_reconnect_lists_its_entries_as_the_acting_principal_and_binds_them_fleet_wide(harness, monkeypatch):
    records, _store, flows, _events, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail", "cal"])
    admin = _ActAdmin()
    bus = _real_broadcast(monkeypatch, admin)
    flow = _reconnect_flow(flows, ["mail", "cal"])
    monkeypatch.setattr(oauth_client, "exchange_code", _new_tokens)

    with _as(OWNER):
        result = await complete_connect(flow_id=flow.flow_id, code="auth")

    titles = ["acme_cal", "acme_mail"]
    assert result.connection_id == CID
    assert admin.listed == [(titles, CID, OWNER)]
    # This worker bound the listed titles from their kept listings, and the same op went to the fleet.
    assert admin.bound == [titles]
    ((op, targets, local),) = bus.publish_calls
    assert op == {"op": "bind_listed_mcps", "titles": titles}
    assert targets is None
    assert local is not None
    assert local.outcome.value == "applied"


async def test_a_toggle_on_completion_lists_the_sub_services_it_enables(harness, monkeypatch):
    records, _store, flows, events, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    flow = _flow(operation=FlowOperation.TOGGLE_SUBSERVICE_ON, reconnect_cid=CID)
    flow.enabled_sub_services = ["cal"]
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _new_tokens)

    await complete_connect(flow_id=flow.flow_id, code="auth")

    assert events["listings"] == [(["acme_cal", "acme_mail"], CID, None)]
    assert [b["op"] for b in events["broadcasts"]] == [
        BindListedMcps(op="bind_listed_mcps", titles=["acme_cal", "acme_mail"])
    ]
    assert events["broadcasts"][0]["publish_on_local_failure"] == (Exception,)


async def test_a_fresh_connects_completion_lists_its_entries(harness, monkeypatch):
    records, _store, flows, events, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)

    result = await complete_connect(flow_id=flow.flow_id, code="auth")

    enabled = records[result.connection_id].enabled_sub_services
    assert enabled
    assert events["listings"] == [([f"acme_{sub}" for sub in enabled], result.connection_id, None)]


async def test_a_listing_that_lists_nothing_binds_nothing_and_the_act_stands(harness, monkeypatch):
    records, _store, flows, events, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    flow = _reconnect_flow(flows, ["mail"])
    monkeypatch.setattr(oauth_client, "exchange_code", _new_tokens)
    tai42_app.admin.refused = True  # type: ignore[attr-defined]

    result = await complete_connect(flow_id=flow.flow_id, code="auth")

    assert result.connection_id == CID
    assert events["listings"] == [(["acme_mail"], CID, None)]
    assert events["broadcasts"] == []
    assert records[CID].access_token.get_secret_value() == "new-at"


async def test_a_failing_local_bind_still_reaches_the_fleet_and_raises(harness, monkeypatch):
    """The reconnect is already persisted, so the siblings are asked even when this worker's bind fails;
    the failure then surfaces loudly."""
    records, _store, flows, _events, _ = harness
    records[CID] = make_oauth_record(enabled_sub_services=["mail"])
    admin = _ActAdmin(error=RuntimeError("bind broke"))
    bus = _real_broadcast(monkeypatch, admin)
    flow = _reconnect_flow(flows, ["mail"])
    monkeypatch.setattr(oauth_client, "exchange_code", _new_tokens)

    with pytest.raises(FleetBroadcastError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    ((op, _targets, local),) = bus.publish_calls
    assert op == {"op": "bind_listed_mcps", "titles": ["acme_mail"]}
    assert local is not None
    assert local.outcome.value == "failed"
    assert records[CID].state == "connected"


async def test_an_administrator_remaking_the_shared_connection_lists_with_the_shared_one_while_holding_their_own(
    harness, monkeypatch
):
    records, _store, flows, events, _ = harness
    shared = "22222222-2222-4222-8222-222222222222"
    records[CID] = make_oauth_record(owner="admin", enabled_sub_services=["mail"])
    records[shared] = make_oauth_record(
        connection_id=shared, owner=DEPLOYMENT_PRINCIPAL, visibility="shared", enabled_sub_services=["mail"]
    )
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=shared)
    flow.enabled_sub_services = ["mail"]
    flows[flow.flow_id] = flow
    monkeypatch.setattr(oauth_client, "exchange_code", _new_tokens)

    with _as("admin"):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert events["listings"] == [(["acme_mail"], shared, "admin")]


# -- the completion's write is the owner's: under the record's lock and the owner's standing ---------------

_SHARE_RELEASED = "share released"


@pytest.fixture
def standing(monkeypatch) -> FakeAccessControlPg:
    """Access control on over a fake access-control database holding the flow's owner and the enabled ``user:carol``.

    The end of every share of the principal guard's lock is logged beside the statements.
    """
    fake = FakeAccessControlPg()
    fake.add_principal(OWNER)
    fake.add_principal("user:carol")
    install_access_control_on(monkeypatch, fake)
    store_type = type(access_control_store())
    shared = store_type.shared_guard_txn

    @asynccontextmanager
    async def logged_share(self, user_ids):
        try:
            async with shared(self, user_ids) as share:
                yield share
        finally:
            fake.executed.append(_SHARE_RELEASED)

    monkeypatch.setattr(store_type, "shared_guard_txn", logged_share)
    return fake


def _end(pg: FakeAccessControlPg, principal: str) -> None:
    next(row for row in pg.principals if row["user_id"] == principal)["disabled"] = True


def _fresh_tokens_and_revocations(monkeypatch, log: list[str] | None = None) -> list[str]:
    revoked: list[str] = []

    async def fresh(**kwargs):
        if log is not None:
            log.append("exchange")
        return _token_response(refresh_token="fresh-rt")

    async def fake_revoke(*, descriptor, resolved, client, token):
        if log is not None:
            log.append("revoke")
        revoked.append(token)
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "exchange_code", fresh)
    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    return revoked


@pytest.mark.parametrize("operation", [FlowOperation.RECONNECT, FlowOperation.TOGGLE_SUBSERVICE_ON])
@pytest.mark.parametrize(
    ("visibility", "let_go"),
    # A private connection ends with its owner; a shared one passes to an administrator, its grant with it.
    [("private", ["fresh-rt"]), ("shared", [])],
)
async def test_a_regrant_for_an_ended_owner_writes_nothing_and_revokes_the_grant_of_a_private_connection(
    harness, monkeypatch, standing, operation, visibility, let_go
):
    records, store, flows, _, _ = harness
    as_read = make_oauth_record(visibility=visibility)
    records[CID] = as_read
    flow = _flow(operation=operation, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    revoked = _fresh_tokens_and_revocations(monkeypatch)
    _end(standing, OWNER)

    with bound_caller_identity(OWNER), pytest.raises(OwnerEndedError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert records[CID] == as_read
    assert store.puts == []
    assert revoked == let_go


@pytest.mark.parametrize("operation", [FlowOperation.RECONNECT, FlowOperation.TOGGLE_SUBSERVICE_ON])
@pytest.mark.parametrize("gone", ["before-the-write", "at-the-write"])
async def test_a_regrant_of_a_connection_that_is_gone_revokes_the_fresh_grant_and_logs_it(
    harness, monkeypatch, caplog, operation, gone
):
    records, _, flows, _, _ = harness
    flow = _flow(operation=operation, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    revoked = _fresh_tokens_and_revocations(monkeypatch)
    if gone == "at-the-write":
        records[CID] = make_oauth_record()
        load = load_record_with_blob

        async def deleted_since(cid, **kwargs):
            loaded = await load(cid, **kwargs)
            del records[cid]
            return loaded

        monkeypatch.setattr(making, "load_record_with_blob", deleted_since)

    with caplog.at_level(logging.WARNING), pytest.raises(ConnectionNotFoundError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert revoked == ["fresh-rt"]
    assert "revoked orphaned fresh grant for connector acme (outcome=success)" in caplog.text


async def test_a_sub_service_switched_off_while_a_sign_in_is_open_stays_off(harness, monkeypatch):
    """Both flows start on ``mail`` and ``cal`` enabled; ``cal`` is switched off before either completes."""
    records, _, _, _, _ = harness
    records[CID] = make_oauth_record(
        enabled_sub_services=["mail", "cal"], granted_scopes=["mail.read", "mail.send", "cal.read"]
    )
    monkeypatch.setattr(oauth_client, "exchange_code", _exchange_ok)
    started = await start_reconnect(connection_id=CID, way=None, fields={}, return_url=None, origin=ORIGIN)
    assert isinstance(started, StartConnectResult)
    await patch_sub_services(connection_id=CID, desired=["mail"], return_url=None, origin=ORIGIN)

    await complete_connect(flow_id=started.flow_id, code="auth")
    assert records[CID].enabled_sub_services == ["mail"]

    consent = await patch_sub_services(connection_id=CID, desired=["mail", "cal"], return_url=None, origin=ORIGIN)
    assert consent.flow_id is not None
    records[CID] = records[CID].rewritten({"enabled_sub_services": []})
    await complete_connect(flow_id=consent.flow_id, code="auth")
    assert records[CID].enabled_sub_services == ["cal"]


async def test_a_reconnect_completion_of_a_record_passed_to_another_owner_is_refused_and_writes_nothing(
    harness, monkeypatch, standing
):
    records, store, flows, _, _ = harness
    as_read = make_oauth_record(owner="user:carol", visibility="shared")
    records[CID] = as_read
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    revoked = _fresh_tokens_and_revocations(monkeypatch)

    with bound_caller_identity(OWNER), pytest.raises(RecordOutOfReachError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert records[CID] == as_read
    assert store.puts == []
    assert revoked == []


async def test_a_fresh_connect_s_completion_for_an_ended_owner_creates_nothing_and_revokes_the_fresh_grant(
    harness, monkeypatch, standing
):
    records, store, flows, _, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    revoked = _fresh_tokens_and_revocations(monkeypatch)
    _end(standing, OWNER)

    with bound_caller_identity(OWNER), pytest.raises(OwnerEndedError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert records == {}
    assert store.puts == []
    assert revoked == ["fresh-rt"]


async def test_a_reconnect_completion_writes_under_the_record_s_lock_and_the_owner_s_standing_after_the_exchange(
    harness, monkeypatch, standing
):
    records, store, flows, _, _ = harness
    records[CID] = make_oauth_record(state="revoked")
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=CID)
    flows[flow.flow_id] = flow
    _fresh_tokens_and_revocations(monkeypatch, standing.executed)
    put = store.put

    async def logged_put(connection, **kwargs):
        standing.executed.append("put")
        return await put(connection, **kwargs)

    monkeypatch.setattr(store, "put", logged_put)

    with bound_caller_identity(OWNER):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert standing.executed == [
        "exchange",
        SHARE_LOCK_SQL,
        RECORD_LOCK_SQL,
        PRINCIPALS_READ_SQL,
        UNLANDED_TRANSFERS_SQL,
        "put",
        _SHARE_RELEASED,
    ]


async def test_a_fresh_connect_s_refused_completion_revokes_its_grant_after_the_share_is_released(
    harness, monkeypatch, standing
):
    _, _, flows, _, _ = harness
    flow = _flow()
    flows[flow.flow_id] = flow
    _fresh_tokens_and_revocations(monkeypatch, standing.executed)
    _end(standing, OWNER)

    with bound_caller_identity(OWNER), pytest.raises(OwnerEndedError):
        await complete_connect(flow_id=flow.flow_id, code="auth")

    assert standing.executed == ["exchange", SHARE_LOCK_SQL, PRINCIPALS_READ_SQL, _SHARE_RELEASED, "revoke"]
