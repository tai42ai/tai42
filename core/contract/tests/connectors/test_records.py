"""Validator tests for ``connectors/models.py`` — the connection record, the connector ref,
the resolver's result and the request models of ``/api/connections/*``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.connectors import (
    ConnectAskHold,
    ConnectionRefusedByResolverError,
    ConnectorClientRequiredError,
)
from tai42_contract.connectors.models import (
    CONNECTION_KIND,
    ConnectAskOutcome,
    ConnectionCredential,
    ConnectionFlowView,
    ConnectionGrant,
    ConnectionRecord,
    ConnectorRef,
    PatchSubServicesRequest,
    ReconnectRequest,
    ResolvedConnection,
    StartConnectRequest,
)
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.ownership import OwnershipLevel

UUID = "12345678-1234-1234-1234-123456789ABC"


def _now() -> datetime:
    return datetime.now(UTC)


def _oauth_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "acme",
        "way": "signin",
        "kind": "oauth",
        "account_identity": "alice@example.invalid",
        "enabled_sub_services": ["mail"],
        "access_token": "a-token",
        "refresh_token": "r-token",
        "access_token_expires_at": _now(),
        "created_at": _now(),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


def _form_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "local",
        "way": "token",
        "kind": "form",
        "enabled_sub_services": ["files"],
        "config_values": {"api_key": "v"},
        "created_at": _now(),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


# -- ConnectionRecord ---------------------------------------------------------


def test_a_connection_is_a_personal_owned_kind_shareable_with_everyone():
    assert CONNECTION_KIND.level is OwnershipLevel.PERSONAL
    assert CONNECTION_KIND.key == "connections"
    shared = _oauth_record(visibility="shared", shared_with="*")
    assert shared.shared
    assert not _oauth_record().shared
    with pytest.raises(ValidationError, match="shared with the whole deployment or not at all"):
        _oauth_record(visibility="shared", shared_with=["bob"])


def test_a_connection_has_an_owner():
    with pytest.raises(ValidationError, match="owner"):
        _oauth_record(owner="")


def test_a_connection_is_never_disabled():
    with pytest.raises(ValidationError, match="never disabled"):
        _oauth_record(enabled=False)


def test_the_connection_id_is_normalized_and_checked():
    assert _oauth_record().connection_id == UUID.lower()
    with pytest.raises(ValidationError, match="not a valid UUID"):
        _oauth_record(connection_id="nope")


def test_the_connector_and_the_way_are_slugs():
    with pytest.raises(ValidationError, match="lowercase"):
        _oauth_record(connector_id="Acme")
    with pytest.raises(ValidationError, match="lowercase"):
        _oauth_record(way="Sign-In")


def test_sub_services_are_slugs_and_may_be_none():
    assert _form_record(enabled_sub_services=[]).enabled_sub_services == []
    with pytest.raises(ValidationError, match="lowercase"):
        _form_record(enabled_sub_services=["Files"])


def test_datetimes_are_timezone_aware_and_utc():
    with pytest.raises(ValidationError, match="timezone-aware"):
        _oauth_record(created_at=datetime(2026, 1, 1))
    plus_two = timezone(timedelta(hours=2))
    record = _oauth_record(created_at=datetime(2026, 1, 1, 12, tzinfo=plus_two))
    assert record.created_at.tzinfo == UTC


def test_an_oauth_connection_holds_a_token_and_an_identity_and_no_values():
    with pytest.raises(ValidationError, match="requires an access token"):
        _oauth_record(access_token=None)
    with pytest.raises(ValidationError, match="requires account_identity"):
        _oauth_record(account_identity=None)
    with pytest.raises(ValidationError, match="config_values"):
        _oauth_record(config_values={"k": "v"})


def test_a_form_connection_holds_values_and_no_token_grant_or_scopes():
    with pytest.raises(ValidationError, match="must not carry tokens"):
        _form_record(access_token="x")
    with pytest.raises(ValidationError, match="grant"):
        _form_record(grant=ConnectionGrant(issuer="https://auth.example.invalid"))
    with pytest.raises(ValidationError, match="scopes_wanted"):
        _form_record(scopes_wanted=["x"])


def test_the_state_carries_its_text_in_error_and_may_carry_it_in_revoked():
    assert _oauth_record().state == "connected"
    errored = _oauth_record(state="error", state_text="the vendor app is gone")
    assert errored.state_text == "the vendor app is gone"
    reason = "replaced by Bob's shared connection on 2026-12-01"
    assert _oauth_record(state="revoked", state_text=reason).state_text == reason
    assert _oauth_record(state="revoked").state_text is None
    with pytest.raises(ValidationError, match="state_text"):
        _oauth_record(state="error")
    with pytest.raises(ValidationError, match="state_text"):
        _oauth_record(state="connected", state_text="x")
    with pytest.raises(ValidationError, match="state_text"):
        _oauth_record(state="expired", state_text="x")


def test_a_revoked_oauth_connection_may_hold_no_token():
    revoked = _oauth_record(state="revoked", access_token=None, refresh_token=None, access_token_expires_at=None)
    assert revoked.access_token is None
    with pytest.raises(ValidationError, match="requires an access token"):
        _oauth_record(state="expired", access_token=None)


def test_the_vendor_revocation_is_one_of_three_answers_or_none():
    assert _oauth_record().vendor_revocation is None
    assert _oauth_record(vendor_revocation="failed").vendor_revocation == "failed"
    with pytest.raises(ValidationError):
        _oauth_record(vendor_revocation="maybe")


def test_the_storage_json_exposes_the_secrets_and_round_trips():
    grant = ConnectionGrant(issuer="https://auth.example.invalid", resource="https://mcp.example.invalid/mcp")
    record = _oauth_record(grant=grant, scopes_wanted=["files.write"], vendor_revocation="revoked")
    stored = json.loads(record.to_storage_json())
    assert stored["access_token"] == "a-token"
    loaded = ConnectionRecord.model_validate_json(record.to_storage_json())
    assert loaded.grant == grant
    assert loaded.vendor_revocation == "revoked"
    assert loaded.owner == "alice"
    form = ConnectionRecord.model_validate_json(_form_record().to_storage_json())
    assert form.config_values["api_key"].get_secret_value() == "v"


def test_a_connection_record_refuses_an_unknown_key():
    data = json.loads(_form_record().to_storage_json())
    data["nickname"] = "files"
    with pytest.raises(ValidationError, match="nickname"):
        ConnectionRecord.model_validate(data)


# -- ConnectorRef -------------------------------------------------------------


def test_a_connector_ref_names_the_connector_and_its_sub_service():
    ref = ConnectorRef(connector_id="acme", sub_service="mail")
    assert ref.sub_service == "mail"
    assert ConnectorRef(connector_id="acme").sub_service is None
    with pytest.raises(ValidationError, match="lowercase"):
        ConnectorRef(connector_id="Acme")
    with pytest.raises(ValidationError, match="extra"):
        ConnectorRef.model_validate({"connector_id": "acme", "connection_id": UUID})


# -- ResolvedConnection -------------------------------------------------------


def test_the_resolved_credential_keeps_its_values_secret():
    resolved = ResolvedConnection(
        id=UUID.lower(),
        connector_id="acme",
        shared=False,
        way="token",
        enabled_sub_services=[],
        credential=ConnectionCredential(fields={"api_key": "plain-value"}),  # type: ignore[dict-item]
    )
    assert "plain-value" not in repr(resolved)
    assert resolved.credential.fields["api_key"].get_secret_value() == "plain-value"
    assert resolved.expires_at is None


# -- request models -----------------------------------------------------------


def test_the_start_body_names_a_connector_and_optionally_a_way():
    body = StartConnectRequest(connector_id="acme")
    assert body.way is None
    assert body.fields == {}
    with pytest.raises(ValidationError, match="extra"):
        StartConnectRequest.model_validate({"connector_id": "acme", "alias": "x"})


def test_the_reconnect_body_takes_a_way_its_fields_and_a_return_url():
    body = ReconnectRequest(way="token", fields={"api_key": "v"}, return_url="/done")
    assert body.way == "token"


def test_both_bodies_name_the_ask_the_flow_completes_or_none():
    assert StartConnectRequest(connector_id="acme").ask is None
    assert ReconnectRequest().ask is None
    assert StartConnectRequest(connector_id="acme", ask="a1").ask == "a1"
    assert ReconnectRequest(ask="a1").ask == "a1"


def test_a_form_flow_s_answer_is_the_record_with_the_ask_s_outcome_absent_where_none():
    record = ConnectionFlowView(
        connection_id="c1",
        connector_id="acme",
        way="token",
        kind="form",
        owner="alice",
        visibility="private",
        state="connected",
        holds_slot=True,
        enabled_sub_services=[],
        granted_scopes=[],
        created_at=datetime.now(UTC),
        ask_held="bind the account first",
    )
    assert (record.ask_held, record.ask_closed) == ("bind the account first", None)
    assert ConnectAskOutcome().model_dump(exclude_none=True) == {}


def test_a_hold_carries_the_text_the_person_reads():
    hold = ConnectAskHold("bind the account first")
    assert hold.text == str(hold) == "bind the account first"


def test_the_sub_services_patch_is_bounded():
    assert PatchSubServicesRequest(enabled_sub_services=[f"s{i}" for i in range(64)])
    with pytest.raises(ValidationError, match="at most 64"):
        PatchSubServicesRequest(enabled_sub_services=[f"s{i}" for i in range(65)])
    with pytest.raises(ValidationError, match="at least 1"):
        PatchSubServicesRequest(enabled_sub_services=[])


# -- errors -------------------------------------------------------------------


def test_the_vendor_app_error_names_the_connector_and_its_kind():
    exc = ConnectorClientRequiredError("remote")
    assert exc.connector_id == "remote"
    assert "vendor app" in str(exc)
    assert error_kind(exc) is ErrorKind.UNAVAILABLE


def test_a_resolver_refusal_is_bad_input():
    assert error_kind(ConnectionRefusedByResolverError("connector acme is not installed")) is ErrorKind.BAD_INPUT
