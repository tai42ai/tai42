"""Connections router: the connectors directory and the connections views, connect/reconnect/patch/
disconnect, and the oauth/complete decode flow."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectAskOutcome, ConnectionState
from tai42_contract.connectors.service import (
    CompleteConnectResult,
    ConnectionConflictError,
    DisconnectResult,
    FlowOperation,
    PatchResult,
    StartConnectResult,
)
from tai42_contract.ownership import OwnerEndedError, RecordOutOfReachError

import tai42_skeleton.operations.connections as conn_ops
import tai42_skeleton.routers.connections as router
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import state
from tai42_skeleton.connectors.oauth.authorization import OAuthAuthorizationCancelledError
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.catalog_store import ConnectorCategory
from tai42_skeleton.connectors.store.persistence import ServedRecord
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations.errors import standing_changed_refusal

from .._fakes.ownership_check import set_ownership_gate
from .._http_responses import response_data, response_error, response_json
from ..connectors.conftest import (
    CID2,
    installed,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from ._json_body_stand_in import json_body_stand_in


@pytest.fixture(autouse=True)
def _connector_store_configured(monkeypatch):
    # the connector surface answers OFF with no store configured. These tests
    # exercise the ON feature (a fake DB stands in), so satisfy the presence gate.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")


def _record(cid: str = "c1", state: ConnectionState = "connected"):
    return make_oauth_record(connection_id="11111111-1111-4111-8111-111111111111", state=state).model_copy(
        update={"connection_id": cid}
    )


@pytest.fixture
def wiring(monkeypatch, http_edge):
    # Access control off: the deployment's own principal owns every record and every act is its own.
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(router, "compute_deployment_origin", lambda r: "https://app")
    registry.reset_registry()
    registry.register_connector(installed(make_oauth_descriptor()))
    yield SimpleNamespace()
    registry.reset_registry()


# -- Views -------------------------------------------------------------------


async def test_the_directory_reports_ways_and_cardinality(wiring, monkeypatch):
    async def _categories():
        return [ConnectorCategory(id="productivity", display_name="Productivity", sort_order=2)]

    monkeypatch.setattr(conn_ops, "fetch_categories", _categories)
    resp = await router.connectors(json_body_stand_in())
    body = response_data(resp)
    (row,) = body["connectors"]
    assert (row["id"], row["item"], row["cardinality"]) == ("acme", "acme", "one")
    assert [(way["id"], way["label"], way["kind"], way["fields"]) for way in row["ways"]] == [
        ("signin", "Sign in", "oauth", [])
    ]
    assert row["sub_services"][0]["scopes"] == ["mail.read", "mail.send"]
    assert body["categories"] == [{"id": "productivity", "display_name": "Productivity", "sort_order": 2}]


async def test_connections_list_excludes_secrets(wiring, monkeypatch):
    _listing(monkeypatch, [_record()])
    resp = await router.connections(json_body_stand_in())
    data = response_data(resp)
    assert data["total"] == 1
    assert data["unhealthy"] == 0
    item = data["items"][0]
    assert (item["connection_id"], item["way"], item["holds_slot"]) == ("c1", "signin", True)
    assert "access_token" not in item
    assert "config_values" not in item


async def test_connections_list_rejects_non_integer_limit_400(wiring):
    # The HTTP-edge extractor parses ?limit; a non-integer is a loud 400.
    resp = await router.connections(json_body_stand_in(query_params={"limit": "abc"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_connections_list_rejects_an_invalid_state_400(wiring, monkeypatch):
    _listing(monkeypatch, [])
    resp = await router.connections(json_body_stand_in(query_params={"state": "bogus"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_get_connection_404(wiring, monkeypatch):
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({}))
    resp = await router.connection(json_body_stand_in(connection_id="missing"))
    assert resp.status_code == 404


# -- Connect / reconnect / patch / disconnect --------------------------------


async def test_start_connect_oauth(wiring, monkeypatch):
    async def _start(**kw):
        assert (kw["origin"], kw["connector_id"], kw["way"], kw["fields"]) == ("https://app", "acme", "signin", {})
        return StartConnectResult(flow_id="f1", authorize_url="https://gh/auth")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin"}))
    assert response_data(resp) == {"flow_id": "f1", "authorize_url": "https://gh/auth"}


async def test_connect_doors_pass_an_omitted_return_url_through_unresolved(wiring, monkeypatch):
    # The connection service resolves an omitted return_url to the declared connectors page;
    # the HTTP door passes the omission through.
    seen: dict[str, object] = {}

    async def _capture(**kw):
        seen[kw.get("connection_id", "start")] = kw["return_url"]
        return StartConnectResult(flow_id="f1", authorize_url="https://gh/auth")

    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({"c1": _record()}))
    monkeypatch.setattr(router.connection_service, "start_connect", _capture)
    monkeypatch.setattr(router.connection_service, "start_reconnect", _capture)
    await router.start_connect(json_body_stand_in({"connector_id": "acme"}))
    await router.reconnect(json_body_stand_in({}, connection_id="c1"))
    assert seen == {"start": None, "c1": None}

    async def _patch(**kw):
        seen["patch"] = kw["return_url"]
        return PatchResult(
            connection_id="c1",
            enabled_sub_services=["repo"],
            consent_required=True,
            flow_id="f2",
            authorize_url="https://gh/auth",
        )

    monkeypatch.setattr(router.connection_service, "patch_sub_services", _patch)
    await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": ["repo"]}, connection_id="c1"))
    assert seen["patch"] is None


async def test_start_connect_form_way_answers_the_connection(wiring, monkeypatch):
    async def _start(**kw):
        assert kw["fields"] == {"api_key": "k"}
        return make_form_record(connection_id=CID2)

    registry.register_connector(installed(make_form_stdio_descriptor()))
    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "widgets", "fields": {"api_key": "k"}}))
    assert resp.status_code == 200, response_json(resp)
    body = response_data(resp)
    # The connect's write claimed the record's slot.
    assert (body["connection_id"], body["way"], body["kind"], body["holds_slot"]) == (CID2, "key", "form", True)
    assert "k" not in json.dumps(body.get("config_values", {}))


def _ask_seams(monkeypatch, outcome: ConnectAskOutcome | None = None, refusal: Exception | None = None) -> list:
    """The connect ask's read and completion as the operations reach them; each call recorded in order."""
    calls: list[tuple[str, ...]] = []

    async def _read(ask_id, connector_id):
        calls.append(("read", ask_id, connector_id))
        if refusal is not None:
            raise refusal

    async def _complete(record, ask_id):
        calls.append(("complete", record.connection_id, ask_id))
        return outcome or ConnectAskOutcome()

    monkeypatch.setattr(conn_ops, "read_connect_ask", _read)
    monkeypatch.setattr(conn_ops, "complete_connect_ask", _complete)
    return calls


async def test_a_form_connect_naming_an_ask_reads_it_first_and_answers_the_record_with_its_outcome(wiring, monkeypatch):
    calls = _ask_seams(monkeypatch, ConnectAskOutcome(ask_held="bind it first"))

    async def _start(**kw):
        calls.append(("start", kw["ask"]))
        return make_form_record(connection_id=CID2)

    registry.register_connector(installed(make_form_stdio_descriptor()))
    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    body = {"connector_id": "widgets", "fields": {"api_key": "k"}, "ask": "a1"}
    resp = await router.start_connect(json_body_stand_in(body))
    assert resp.status_code == 200, response_json(resp)
    answered = response_data(resp)
    assert (answered["connection_id"], answered["ask_held"]) == (CID2, "bind it first")
    assert "ask_closed" not in answered
    assert calls == [("read", "a1", "widgets"), ("start", "a1"), ("complete", CID2, "a1")]


async def test_a_form_connect_whose_ask_was_answered_carries_no_outcome_member(wiring, monkeypatch):
    _ask_seams(monkeypatch)

    async def _start(**kw):
        return make_form_record(connection_id=CID2)

    registry.register_connector(installed(make_form_stdio_descriptor()))
    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "widgets", "ask": "a1"}))
    answered = response_data(resp)
    assert "ask_held" not in answered
    assert "ask_closed" not in answered


async def test_a_connect_whose_ask_the_read_refuses_answers_the_refusal_and_starts_nothing(wiring, monkeypatch):
    calls = _ask_seams(monkeypatch, refusal=BadRequestError("ask a1 is not a connect ask of acme"))

    async def _start(**kw):
        raise AssertionError("nothing starts on a refused ask")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "ask": "a1"}))
    assert resp.status_code == 400
    assert response_error(resp) == "ask a1 is not a connect ask of acme"
    assert calls == [("read", "a1", "acme")]


async def test_an_oauth_reconnect_reads_the_ask_against_the_connection_s_connector_and_carries_it(wiring, monkeypatch):
    calls = _ask_seams(monkeypatch)
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({"c1": _record()}))

    async def _reconnect(**kw):
        calls.append(("start", kw["ask"]))
        return StartConnectResult(flow_id="f1", authorize_url="https://gh/auth")

    monkeypatch.setattr(router.connection_service, "start_reconnect", _reconnect)
    resp = await router.reconnect(json_body_stand_in({"ask": "a1"}, connection_id="c1"))
    assert response_data(resp) == {"flow_id": "f1", "authorize_url": "https://gh/auth"}
    # An oauth way's flow ends at its sign-in's completion, which completes the ask.
    assert calls == [("read", "a1", "acme"), ("start", "a1")]


async def test_start_connect_validation_400(wiring):
    resp = await router.start_connect(json_body_stand_in({"connector_id": ""}))
    assert resp.status_code == 400


async def test_start_connect_validation_400_never_echoes_input_values(wiring):
    # A body that fails the schema on a field carrying a secret (fields) must answer 400
    # WITHOUT the rejected value — only the field path + error type.
    secret = "SUPER-SECRET-abc123"
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "fields": secret}))
    assert resp.status_code == 400
    # The secret value never appears anywhere in the serialized error body.
    assert secret not in bytes(resp.body).decode()
    body = response_json(resp)
    assert body["error"] == "invalid request body"
    # The body still names WHICH field failed (path) and its error type — no value.
    fields = body["fields"]
    assert any(f["loc"] == ["fields"] for f in fields)
    assert all("input" not in f and "ctx" not in f for f in fields)


async def test_start_connect_second_private_connection_409(wiring, monkeypatch):
    async def _start(**kw):
        raise ConnectionConflictError("you already have a connection for acme; reconnect or disconnect it")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme"}))
    assert resp.status_code == 409


async def test_start_connect_oauth_error_maps_to_400(wiring, monkeypatch):
    """An off-list Origin surfaces from the service as RedirectUriNotAllowedError
    (an OAuthError, not a ValueError); the router maps it to a clean 400, not a 500."""

    async def _start(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_reconnect_oauth_error_maps_to_400(wiring, monkeypatch):
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({"c1": _record()}))

    async def _reconnect(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "start_reconnect", _reconnect)
    resp = await router.reconnect(json_body_stand_in({"way": "signin"}, connection_id="c1"))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_oauth_error_maps_to_400(wiring, monkeypatch):
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({"c1": _record()}))

    async def _patch(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "patch_sub_services", _patch)
    resp = await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": ["repo"]}, connection_id="c1"))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_start_connect_malformed_body_400(wiring):
    """A body that fails the contract StartConnectRequest schema (missing the
    required enabled_sub_services) is a 400 in the {"error": ...} envelope, never a
    500 from an escaped pydantic ValidationError."""
    resp = await router.start_connect(json_body_stand_in({"way": "signin"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_malformed_body_400(wiring, monkeypatch):
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({"c1": _record()}))
    resp = await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": []}, connection_id="c1"))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_start_connect_bad_json_and_non_dict_body_400(wiring):
    # The HTTP-edge extractor maps a malformed body to a 400 in the {"error": ...}
    # envelope (bad JSON, and a non-object body), never an escaped 422/500.
    assert (await router.start_connect(json_body_stand_in(ValueError("not json")))).status_code == 400
    resp = await router.start_connect(json_body_stand_in([1, 2]))
    assert resp.status_code == 400
    assert "must be a JSON object" in response_error(resp)


async def test_reconnect_bad_json_and_malformed_body_400(wiring):
    assert (await router.reconnect(json_body_stand_in(ValueError("not json"), connection_id="c1"))).status_code == 400
    # A body failing ReconnectRequest (a way that is not a string) is a 400.
    resp = await router.reconnect(json_body_stand_in({"way": 3}, connection_id="c1"))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_bad_json_400(wiring):
    assert (
        await router.patch_sub_services(json_body_stand_in(ValueError("not json"), connection_id="c1"))
    ).status_code == 400


async def test_oauth_complete_bad_json_400(wiring):
    resp = await router.oauth_complete(json_body_stand_in(ValueError("not json")))
    assert resp.status_code == 400
    assert "invalid JSON body" in response_error(resp)


async def test_disconnect(wiring, monkeypatch):
    async def _load(cid, *, include_expired=False):
        return _record(cid)

    monkeypatch.setattr(conn_ops, "load_record", _load)

    async def _disc(**kw):
        return DisconnectResult(
            connection_id="c1",
            upstream_revoke_outcome="success",
            upstream_revoke_status=200,
        )

    monkeypatch.setattr(router.connection_service, "disconnect", _disc)
    resp = await router.disconnect(json_body_stand_in(connection_id="c1"))
    body = response_data(resp)
    assert body["upstream_revoke_outcome"] == "success"


async def test_disconnect_404(wiring, monkeypatch):
    # A genuinely-absent connection — not found even with lapsed sessions included — is a 404.
    async def _load(cid, *, include_expired=False):
        raise conn_ops.ConnectionNotFoundError(cid)

    monkeypatch.setattr(conn_ops, "load_record", _load)
    resp = await router.disconnect(json_body_stand_in(connection_id="x"))
    assert resp.status_code == 404


async def test_disconnect_does_not_serving_filter_expired(wiring, monkeypatch):
    # The route must NOT gate on a serving-filtered pre-check: a lapsed connection reads as
    # absent through load_served_record_or_none, yet disconnect — which loads with include_expired —
    # still purges it. Modelled by a serving load that finds nothing while the include_expired
    # load finds the record.
    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _served({}))

    async def _load(cid, *, include_expired=False):
        assert include_expired
        return _record(cid)

    monkeypatch.setattr(conn_ops, "load_record", _load)

    async def _disc(**kw):
        return DisconnectResult(
            connection_id="c1",
            upstream_revoke_outcome="success",
            upstream_revoke_status=200,
        )

    monkeypatch.setattr(router.connection_service, "disconnect", _disc)
    resp = await router.disconnect(json_body_stand_in(connection_id="c1"))
    assert resp.status_code == 200
    assert response_data(resp)["upstream_revoke_outcome"] == "success"


# -- oauth/complete (decode) -------------------------------------------------


async def test_oauth_complete_off_is_not_configured(monkeypatch, http_edge):
    # OFF state: with no connector store the flow cannot complete. This door
    # carries a discriminated body with a load-bearing status, so the OFF state rides
    # that native envelope — a 400 with ``kind: "not_configured"``, never ``{"error"}``.
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert resp.status_code == 400
    assert response_json(resp) == {"data": {"kind": "not_configured"}}


async def test_oauth_complete_cancelled(wiring):
    resp = await router.oauth_complete(json_body_stand_in({"error": "access_denied"}))
    assert response_data(resp)["kind"] == "cancelled"


async def test_oauth_complete_missing_fields_400(wiring):
    assert (await router.oauth_complete(json_body_stand_in({"code": "x"}))).status_code == 400
    assert (await router.oauth_complete(json_body_stand_in({"state": "x"}))).status_code == 400


async def test_oauth_complete_state_invalid(wiring, monkeypatch):
    def _decode(s):
        raise state.StateInvalidError("bad")

    monkeypatch.setattr(router.state, "decode", _decode)
    resp = await router.oauth_complete(json_body_stand_in({"state": "bad", "code": "c"}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "StateInvalid"}


async def test_oauth_complete_oauth_error(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        raise oauth_client.OAuthError("exchange failed")

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert resp.status_code == 400
    assert response_data(resp)["reason"] == "OAuthError"


@pytest.mark.parametrize(
    "make_exc",
    [
        lambda: ConnectionConflictError("dup alias"),
        lambda: router.connection_service.ConnectionNotFoundError("c1"),
        lambda: router.connection_service.ConcurrentConnectionUpdateError("c1"),
        lambda: ConnectorClientRequiredError("remote", "the client row is gone"),
        lambda: OwnerEndedError(CONNECTION_KIND, "user:alice"),
        lambda: RecordOutOfReachError(CONNECTION_KIND, "c1"),
        standing_changed_refusal,
    ],
)
async def test_oauth_complete_completion_error_maps_to_failed(wiring, monkeypatch, make_exc):
    """A post-exchange completion failure (alias collision, vanished connection,
    CAS miss, the owner ended or the record passed since the start, the flow's principal
    no longer bound for its ask) is a 4xx discriminated {"kind": "failed"} body, not a raw 500."""
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))
    exc = make_exc()

    async def _complete(**kw):
        raise exc

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert resp.status_code == 400
    body = response_data(resp)
    assert body["kind"] == "failed"
    assert body["reason"] == type(exc).__name__


async def test_oauth_complete_hands_the_redirects_iss_and_error_to_the_completion(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))
    seen: list[dict] = []

    async def _complete(**kw):
        seen.append(kw)
        return CompleteConnectResult(
            connection_id="c1",
            return_url="/connections",
            operation=FlowOperation.CONNECT,
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(
        json_body_stand_in({"state": "ok", "code": "c", "iss": "https://as.example.com"})
    )
    assert response_data(resp)["kind"] == "success"
    assert seen == [{"flow_id": "f1", "code": "c", "iss": "https://as.example.com", "error": None}]


async def test_oauth_complete_an_error_with_a_state_reaches_the_completion(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))
    seen: list[dict] = []

    async def _complete(**kw):
        seen.append(kw)
        raise OAuthAuthorizationCancelledError("the authorization server reported an error")

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "error": "access_denied"}))
    assert resp.status_code == 200
    assert response_data(resp)["kind"] == "cancelled"
    assert seen[0]["error"] == "access_denied"
    assert seen[0]["code"] is None


async def test_oauth_complete_an_error_with_a_state_that_does_not_decode_is_cancelled(wiring, monkeypatch):
    def _decode(s):
        raise state.StateInvalidError("bad")

    monkeypatch.setattr(router.state, "decode", _decode)
    resp = await router.oauth_complete(json_body_stand_in({"state": "bad", "error": "access_denied"}))
    assert response_data(resp)["kind"] == "cancelled"


async def test_oauth_complete_an_error_with_a_wrong_iss_is_failed_and_never_echoed(wiring, monkeypatch):
    # The real completion: the flow record names an issuer, the redirect another.
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))
    flow = state.OAuthFlowState(
        flow_id="f1",
        connector_id="remote",
        owner="user:alice",
        way="signin",
        requested_scopes=[],
        enabled_sub_services=["files"],
        pkce_verifier="v",
        return_url="/connections",
        redirect_uri="https://app/oauth-bridge.html",
        operation=FlowOperation.CONNECT,
        issuer="https://as.example.com",
        client_id="app",
        iss_required=True,
    )

    async def _pop(flow_id):
        return flow

    monkeypatch.setattr(router.connection_service.state, "get_and_delete", _pop)
    resp = await router.oauth_complete(
        json_body_stand_in({"state": "ok", "error": "server-said-SECRET-THING", "iss": "https://evil.example.com"})
    )
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "IssuerMismatch"}
    assert b"SECRET-THING" not in bytes(resp.body)


async def test_oauth_complete_a_non_string_iss_is_400(wiring):
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c", "iss": 3}))
    assert resp.status_code == 400


async def test_oauth_complete_success(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        assert kw["flow_id"] == "f1"
        return CompleteConnectResult(
            connection_id="c1",
            return_url="/connections",
            operation=FlowOperation.CONNECT,
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    body = response_data(resp)
    assert body == {"kind": "success", "connection_id": "c1", "return_url": "/connections"}


async def test_oauth_complete_success_carries_what_the_flow_says_of_its_ask(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        return CompleteConnectResult(
            connection_id="c1",
            return_url="/connections",
            operation=FlowOperation.CONNECT,
            ask_outcome=ConnectAskOutcome(ask_closed="ask a1 was withdrawn (cancelled)"),
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert response_data(resp) == {
        "kind": "success",
        "connection_id": "c1",
        "return_url": "/connections",
        "ask_closed": "ask a1 was withdrawn (cancelled)",
    }


# -- async helpers -----------------------------------------------------------


def _listing(monkeypatch, records):
    """Make the listing read ``records``, each holding its slot, every one of them reached by the caller."""

    async def _all():
        return [ServedRecord(record=record, single=True) for record in records]

    async def _permitting(keyed, act, *, feature):
        return keyed

    monkeypatch.setattr(conn_ops, "load_all_records", _all)
    monkeypatch.setattr(conn_ops, "records_permitting", _permitting)


def _served(records):
    """The record read over ``records``, each holding its slot."""

    async def _f(cid):
        record = records.get(cid)
        return None if record is None else ServedRecord(record=record, single=True)

    return _f
