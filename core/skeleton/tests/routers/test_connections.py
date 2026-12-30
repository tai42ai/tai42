"""Connections router: the connections views, connect/reconnect/patch/
disconnect, and the oauth/complete decode flow."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from tai42_contract.connectors.errors import ConnectorClientRequiredError, ConnectorOutOfReachError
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
from tai42_skeleton.connectors.oauth.crypto import ConnectorStateKeyConfigError
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations.errors import standing_changed_refusal

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_connections import hold_connections
from .._http_responses import response_data, response_error, response_json
from ..connectors.conftest import (
    CID,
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


def _record(state: ConnectionState = "connected"):
    return make_oauth_record(state=state)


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


async def test_connections_list_excludes_secrets(wiring, monkeypatch):
    hold_connections(monkeypatch, _record())
    resp = await router.connections(json_body_stand_in())
    data = response_data(resp)
    assert data["total"] == 1
    assert data["unhealthy"] == 0
    item = data["items"][0]
    assert (item["connection_id"], item["way"], item["holds_slot"]) == (CID, "signin", True)
    assert "access_token" not in item
    assert "config_values" not in item


async def test_connections_list_rejects_non_integer_limit_400(wiring):
    # The HTTP-edge extractor parses ?limit; a non-integer is a loud 400.
    resp = await router.connections(json_body_stand_in(query_params={"limit": "abc"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_connections_list_rejects_an_invalid_state_400(wiring, monkeypatch):
    hold_connections(monkeypatch)
    resp = await router.connections(json_body_stand_in(query_params={"state": "bogus"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_get_connection_404(wiring, monkeypatch):
    hold_connections(monkeypatch)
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

    hold_connections(monkeypatch, _record())
    monkeypatch.setattr(router.connection_service, "start_connect", _capture)
    monkeypatch.setattr(router.connection_service, "start_reconnect", _capture)
    await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin"}))
    await router.reconnect(json_body_stand_in({}, connection_id=CID))
    assert seen == {"start": None, CID: None}

    async def _patch(**kw):
        seen["patch"] = kw["return_url"]
        return PatchResult(
            connection_id=CID,
            enabled_sub_services=["repo"],
            consent_required=True,
            flow_id="f2",
            authorize_url="https://gh/auth",
        )

    monkeypatch.setattr(router.connection_service, "patch_sub_services", _patch)
    await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": ["repo"]}, connection_id=CID))
    assert seen["patch"] is None


async def test_start_connect_form_way_answers_the_connection(wiring, monkeypatch):
    async def _start(**kw):
        assert kw["fields"] == {"api_key": "k"}
        return make_form_record(connection_id=CID2)

    registry.register_connector(installed(make_form_stdio_descriptor()))
    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(
        json_body_stand_in({"connector_id": "widgets", "way": "key", "fields": {"api_key": "k"}})
    )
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

    async def _complete(record, ask_id, *, confirm=False):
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
    body = {"connector_id": "widgets", "way": "key", "fields": {"api_key": "k"}, "ask": "a1"}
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
    resp = await router.start_connect(json_body_stand_in({"connector_id": "widgets", "way": "key", "ask": "a1"}))
    answered = response_data(resp)
    assert "ask_held" not in answered
    assert "ask_closed" not in answered


async def test_a_connect_whose_ask_the_read_refuses_answers_the_refusal_and_starts_nothing(wiring, monkeypatch):
    calls = _ask_seams(monkeypatch, refusal=BadRequestError("ask a1 is not a connect ask of acme"))

    async def _start(**kw):
        raise AssertionError("nothing starts on a refused ask")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin", "ask": "a1"}))
    assert resp.status_code == 400
    assert response_error(resp) == "ask a1 is not a connect ask of acme"
    assert calls == [("read", "a1", "acme")]


async def test_an_oauth_reconnect_reads_the_ask_against_the_connection_s_connector_and_carries_it(wiring, monkeypatch):
    calls = _ask_seams(monkeypatch)
    hold_connections(monkeypatch, _record())

    async def _reconnect(**kw):
        calls.append(("start", kw["ask"]))
        return StartConnectResult(flow_id="f1", authorize_url="https://gh/auth")

    monkeypatch.setattr(router.connection_service, "start_reconnect", _reconnect)
    resp = await router.reconnect(json_body_stand_in({"ask": "a1"}, connection_id=CID))
    assert response_data(resp) == {"flow_id": "f1", "authorize_url": "https://gh/auth"}
    # An oauth way's flow ends at its sign-in's completion, which completes the ask.
    assert calls == [("read", "a1", "acme"), ("start", "a1")]


async def test_a_connect_that_names_no_way_is_refused_naming_the_field(wiring):
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme"}))
    assert resp.status_code == 400
    assert response_json(resp)["fields"] == [{"loc": ["way"], "type": "missing"}]


async def test_start_connect_validation_400_never_echoes_input_values(wiring):
    # A body that fails the schema on a field carrying a secret (fields) must answer 400
    # WITHOUT the rejected value — only the field path + error type.
    secret = "SUPER-SECRET-abc123"
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin", "fields": secret}))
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
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin"}))
    assert resp.status_code == 409


async def test_start_connect_oauth_error_maps_to_400(wiring, monkeypatch):
    """An off-list Origin surfaces from the service as RedirectUriNotAllowedError
    (an OAuthError, not a ValueError); the router maps it to a clean 400, not a 500."""

    async def _start(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "start_connect", _start)
    resp = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_reconnect_oauth_error_maps_to_400(wiring, monkeypatch):
    hold_connections(monkeypatch, _record())

    async def _reconnect(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "start_reconnect", _reconnect)
    resp = await router.reconnect(json_body_stand_in({"way": "signin"}, connection_id=CID))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_oauth_error_maps_to_400(wiring, monkeypatch):
    hold_connections(monkeypatch, _record())

    async def _patch(**kw):
        raise oauth_client.RedirectUriNotAllowedError("origin off-list")

    monkeypatch.setattr(router.connection_service, "patch_sub_services", _patch)
    resp = await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": ["repo"]}, connection_id=CID))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_start_connect_malformed_body_400(wiring):
    """A body that fails the contract StartConnectRequest schema (missing the
    required connector_id) is a 400 in the {"error": ...} envelope, never a
    500 from an escaped pydantic ValidationError."""
    resp = await router.start_connect(json_body_stand_in({"way": "signin"}))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_malformed_body_400(wiring, monkeypatch):
    hold_connections(monkeypatch, _record())
    resp = await router.patch_sub_services(json_body_stand_in({"enabled_sub_services": []}, connection_id=CID))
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
    assert (await router.reconnect(json_body_stand_in(ValueError("not json"), connection_id=CID))).status_code == 400
    # A body failing ReconnectRequest (a way that is not a string) is a 400.
    resp = await router.reconnect(json_body_stand_in({"way": 3}, connection_id=CID))
    assert resp.status_code == 400
    assert "error" in response_json(resp)


async def test_patch_bad_json_400(wiring):
    assert (
        await router.patch_sub_services(json_body_stand_in(ValueError("not json"), connection_id=CID))
    ).status_code == 400


async def test_oauth_complete_bad_json_400(wiring):
    resp = await router.oauth_complete(json_body_stand_in(ValueError("not json")))
    assert resp.status_code == 400
    assert response_data(resp)["kind"] == "failed"
    assert "invalid JSON body" in response_data(resp)["reason"]


async def test_disconnect_answers_what_the_vendor_did_with_the_grant(wiring, monkeypatch):
    hold_connections(monkeypatch, _record())

    async def _disc(**kw):
        return DisconnectResult(connection_id=CID, vendor_revocation="failed", vendor_status=503)

    monkeypatch.setattr(router.connection_service, "disconnect", _disc)
    resp = await router.disconnect(json_body_stand_in(connection_id=CID))
    assert response_data(resp) == {"connection_id": CID, "vendor_revocation": "failed", "vendor_status": 503}


async def test_disconnect_404(wiring, monkeypatch):
    # A genuinely-absent connection — not found even with lapsed sessions included — is a 404.
    hold_connections(monkeypatch)
    resp = await router.disconnect(json_body_stand_in(connection_id="x"))
    assert resp.status_code == 404


async def test_a_lapsed_connection_is_disconnected_though_no_other_read_finds_it(wiring, monkeypatch):
    reads = hold_connections(monkeypatch, _record(), lapsed=True)

    async def _disc(**kw):
        return DisconnectResult(connection_id=CID, vendor_revocation="revoked", vendor_status=200)

    monkeypatch.setattr(router.connection_service, "disconnect", _disc)
    assert (await router.connection(json_body_stand_in(connection_id=CID))).status_code == 404
    assert (await router.disconnect(json_body_stand_in(connection_id=CID))).status_code == 200
    assert reads == [(CID, False), (CID, True)]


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


async def test_oauth_complete_with_no_state_is_a_failed_sign_in(wiring):
    resp = await router.oauth_complete(json_body_stand_in({"code": "x"}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "this sign-in is no longer valid: start again"}


async def test_oauth_complete_state_invalid(wiring, monkeypatch):
    def _decode(s):
        raise state.StateInvalidError("bad signature of s3cret")

    monkeypatch.setattr(router.state, "decode", _decode)
    resp = await router.oauth_complete(json_body_stand_in({"state": "bad", "code": "c"}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "this sign-in is no longer valid: start again"}


async def test_oauth_complete_whose_signing_key_is_missing_says_its_setting(wiring, monkeypatch):
    def _decode(s):
        raise ConnectorStateKeyConfigError("CONNECTORS_STATE_HMAC_KEY is not set")

    monkeypatch.setattr(router.state, "decode", _decode)
    resp = await router.oauth_complete(json_body_stand_in({"state": "s", "code": "c"}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "CONNECTORS_STATE_HMAC_KEY is not set"}


async def test_oauth_complete_oauth_error(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        raise oauth_client.OAuthError("exchange failed")

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "exchange failed"}


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (ConnectionConflictError("you already have a connection for acme"), "you already have a connection for acme"),
        (router.connection_service.ConnectionNotFoundError(CID), "connection not found"),
        (router.connection_service.ConcurrentConnectionUpdateError(CID), "was modified concurrently"),
        (
            ConnectorClientRequiredError("remote", issuer="https://as.example.com", who="an administrator"),
            "the sign-in at https://as.example.com needs client credentials",
        ),
        (ConnectorOutOfReachError("remote"), "connector remote is not yours or does not exist"),
        (OwnerEndedError(CONNECTION_KIND, "user:alice"), "user:alice"),
        (RecordOutOfReachError(CONNECTION_KIND, CID), CID),
        (standing_changed_refusal(), "principal standing changed"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
async def test_oauth_complete_a_refused_completion_is_failed_with_the_refusals_text(
    wiring, monkeypatch, raised, reason
):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        raise raised

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert resp.status_code == 400
    body = response_data(resp)
    assert (set(body), body["kind"]) == ({"kind", "reason"}, "failed")
    assert reason in body["reason"]


async def test_oauth_complete_hands_the_whole_redirect_to_the_completion(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))
    seen: list[dict] = []

    async def _complete(**kw):
        seen.append(kw)
        return CompleteConnectResult(
            connection_id=CID,
            return_url="/connections",
            operation=FlowOperation.CONNECT,
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(
        json_body_stand_in({"state": "ok", "code": "c", "iss": "https://as.example.com", "extras": {"account": "a-1"}})
    )
    assert response_data(resp)["kind"] == "success"
    assert seen == [
        {
            "flow_id": "f1",
            "code": "c",
            "iss": "https://as.example.com",
            "error": None,
            "extras": {"account": "a-1"},
        }
    ]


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
    body = response_data(resp)
    assert body["kind"] == "failed"
    assert "iss" in body["reason"]
    assert b"SECRET-THING" not in bytes(resp.body)


async def test_oauth_complete_a_body_of_another_shape_is_a_failed_sign_in(wiring):
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c", "iss": 3}))
    assert resp.status_code == 400
    assert response_data(resp) == {"kind": "failed", "reason": "invalid request body"}


async def test_oauth_complete_success(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        assert kw["flow_id"] == "f1"
        return CompleteConnectResult(
            connection_id=CID,
            return_url="/connections",
            operation=FlowOperation.CONNECT,
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    body = response_data(resp)
    assert body == {"kind": "success", "connection_id": CID, "return_url": "/connections"}


async def test_oauth_complete_success_carries_what_the_flow_says_of_its_ask(wiring, monkeypatch):
    monkeypatch.setattr(router.state, "decode", lambda s: state.DecodedState(flow_id="f1", origin="https://app"))

    async def _complete(**kw):
        return CompleteConnectResult(
            connection_id=CID,
            return_url="/connections",
            operation=FlowOperation.CONNECT,
            ask_outcome=ConnectAskOutcome(ask="a1", ask_closed="ask a1 was withdrawn (cancelled)"),
        )

    monkeypatch.setattr(router.connection_service, "complete_connect", _complete)
    resp = await router.oauth_complete(json_body_stand_in({"state": "ok", "code": "c"}))
    assert response_data(resp) == {
        "kind": "success",
        "connection_id": CID,
        "return_url": "/connections",
        "ask": "a1",
        "ask_closed": "ask a1 was withdrawn (cancelled)",
    }
