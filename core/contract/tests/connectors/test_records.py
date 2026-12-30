"""Validator tests for ``connectors/models.py`` — the connection record, the connector ref,
the resolver's result and the request models of ``/api/connections/*``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.connectors import (
    ConnectAsk,
    ConnectAskConfirm,
    ConnectAskHold,
    ConnectionAccountTakenError,
    ConnectionRefusedByResolverError,
    ConnectionSealMismatchError,
    ConnectionSlot,
    ConnectionSlotTakenError,
    ConnectorClientRequiredError,
    ConnectorOutOfReachError,
    slot_of,
)
from tai42_contract.connectors.models import (
    CONNECTION_KIND,
    ConfirmAskRequest,
    ConnectAskOutcome,
    ConnectionCredential,
    ConnectionFacts,
    ConnectionFlowView,
    ConnectionGrant,
    ConnectionRecord,
    ConnectionSettingsRequest,
    ConnectorRef,
    DisconnectResponse,
    PatchSubServicesRequest,
    ReconnectRequest,
    ResolvedConnection,
    StartConnectRequest,
)
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.ownership import OwnedRecord, OwnershipLevel

UUID = "12345678-1234-1234-1234-123456789ABC"


def _now() -> datetime:
    return datetime.now(UTC)


def _oauth_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "acme",
        "connector_display_name": "Acme",
        "way": "signin",
        "kind": "oauth",
        "account_identity": "alice@example.invalid",
        "enabled_sub_services": ["mail"],
        "access_token": "a-token",
        "refresh_token": "r-token",
        "access_token_expires_at": _now(),
        "single": True,
        "created_at": _now(),
        "credential_written_at": _now(),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


def _form_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "local",
        "connector_display_name": "Local",
        "way": "token",
        "kind": "form",
        "enabled_sub_services": ["files"],
        "config_values": {"api_key": "v"},
        "single": True,
        "created_at": _now(),
        "credential_written_at": _now(),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


def _record(kind: str, **overrides: Any) -> ConnectionRecord:
    """A connection of ``kind`` with no secret but the overrides'."""
    bare: dict[str, Any] = {"kind": kind, "config_values": {}}
    return _form_record(**bare | overrides)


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
    with pytest.raises(ValidationError, match="not a valid UUID"):
        _oauth_record(connection_id=UUID + "\n")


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
    with pytest.raises(ValidationError, match="timezone-aware"):
        _oauth_record(credential_written_at=datetime(2026, 1, 1))
    plus_two = timezone(timedelta(hours=2))
    record = _oauth_record(created_at=datetime(2026, 1, 1, 12, tzinfo=plus_two))
    assert record.created_at.tzinfo == UTC


def test_the_facts_a_maker_must_give_have_no_default():
    for name in ("connector_display_name", "single", "credential_written_at"):
        with pytest.raises(ValidationError, match=name):
            ConnectionFacts.model_validate(_form_record().facts().model_dump(exclude={name}))


def test_every_kind_may_carry_the_account_and_its_details():
    for kind in ("form", "none", "external"):
        record = _record(kind, account_identity="acct-1", details={"plan": "basic"})
        assert (record.account_identity, record.details) == ("acct-1", {"plan": "basic"})
    assert _oauth_record(account_identity=None).account_identity is None
    assert _form_record().details == {}


def test_an_oauth_connection_holds_a_token_and_no_values():
    with pytest.raises(ValidationError, match="requires an access token"):
        _oauth_record(access_token=None)
    with pytest.raises(ValidationError, match="config_values"):
        _oauth_record(config_values={"k": "v"})


@pytest.mark.parametrize("kind", ["form", "none"])
def test_a_form_or_none_connection_holds_no_token_expiry_grant_or_scopes(kind: str):
    with pytest.raises(ValidationError, match="must not carry tokens"):
        _record(kind, access_token="x")
    with pytest.raises(ValidationError, match="must not carry a refresh token"):
        _record(kind, refresh_token="x")
    with pytest.raises(ValidationError, match="must not carry an expiry"):
        _record(kind, access_token_expires_at=_now())
    with pytest.raises(ValidationError, match="grant"):
        _record(kind, grant=ConnectionGrant(issuer="https://auth.example.invalid"))
    with pytest.raises(ValidationError, match="scopes_wanted"):
        _record(kind, scopes_wanted=["x"])


def test_a_none_connection_holds_no_values():
    assert _record("none").config_values == {}
    with pytest.raises(ValidationError, match="config_values"):
        _record("none", config_values={"api_key": "v"})


def test_an_external_connection_holds_a_token_its_expiry_and_values_but_no_grant():
    expiry = _now()
    record = _record("external", access_token="t", access_token_expires_at=expiry, config_values={"cert": "c"})
    assert record.access_token_expires_at == expiry
    assert not record.holds_grant
    assert _record("external").access_token is None
    with pytest.raises(ValidationError, match="must not carry a refresh token"):
        _record("external", refresh_token="x")
    with pytest.raises(ValidationError, match="grant"):
        _record("external", grant=ConnectionGrant(issuer="https://auth.example.invalid"))


def test_the_state_text_is_required_in_error_and_absent_in_connected():
    assert _oauth_record().state == "connected"
    with pytest.raises(ValidationError, match="state_text"):
        _oauth_record(state="error")
    with pytest.raises(ValidationError, match="state_text"):
        _oauth_record(state="connected", state_text="x")
    assert _oauth_record(state="error", state_text="the client is gone").state_text == "the client is gone"
    assert _oauth_record(state="expired").state_text is None
    assert _oauth_record(state="expired", state_text="Expired: connect again.").state_text == "Expired: connect again."


_ENDED: dict[str, Any] = {"state": "revoked", "access_token": None, "refresh_token": None}


def test_a_revoked_connection_holds_no_secret_and_may_say_why():
    reason = "replaced by Bob's shared connection on 2026-12-01"
    assert _oauth_record(**_ENDED, state_text=reason).state_text == reason
    assert _oauth_record(**_ENDED).state_text is None
    assert not _oauth_record(**_ENDED).holds_grant
    assert _form_record(state="revoked", config_values={}).state == "revoked"
    for held in ({"access_token": "t"}, {"refresh_token": "t"}):
        with pytest.raises(ValidationError, match="holds no token and no value"):
            _oauth_record(**_ENDED | held)
    with pytest.raises(ValidationError, match="holds no token and no value"):
        _form_record(state="revoked")


def test_the_vendor_revocation_is_one_of_three_answers_or_none():
    assert _oauth_record().vendor_revocation is None
    assert _oauth_record(vendor_revocation="failed").vendor_revocation == "failed"
    with pytest.raises(ValidationError):
        _oauth_record(vendor_revocation="maybe")


def test_a_connection_s_settings_are_a_fact_empty_where_none_is_set():
    assert _form_record().settings == {}
    record = _oauth_record(settings={"max_items": 5, "group": {"names": ["a"]}})
    assert record.facts().settings == {"max_items": 5, "group": {"names": ["a"]}}
    assert ConnectionRecord.opened(record.facts(), record.to_sealed_json()) == record


def test_a_settings_body_names_the_settings_and_nothing_else():
    assert ConnectionSettingsRequest(settings={}).settings == {}
    with pytest.raises(ValidationError, match="settings"):
        ConnectionSettingsRequest.model_validate({})
    with pytest.raises(ValidationError, match="extra"):
        ConnectionSettingsRequest.model_validate({"settings": {}, "max_items": 5})


def test_the_facts_hold_every_field_but_the_secrets():
    record = _oauth_record(details={"plan": "basic"})
    facts = record.facts()
    assert set(ConnectionRecord.model_fields) - set(ConnectionFacts.model_fields) == {
        "access_token",
        "refresh_token",
        "config_values",
    }
    assert facts.model_dump() == record.model_dump(exclude={"access_token", "refresh_token", "config_values"})
    assert "a-token" not in facts.model_dump_json()


def test_the_facts_and_the_sealed_secrets_make_the_record_again():
    grant = ConnectionGrant(issuer="https://auth.example.invalid", resource="https://mcp.example.invalid/mcp")
    for record in (
        _oauth_record(grant=grant, scopes_wanted=["files.write"], vendor_revocation="revoked"),
        _form_record(),
        _record("external", access_token="t", config_values={"cert": "c"}),
        _record("none"),
    ):
        assert ConnectionRecord.opened(record.facts(), record.to_sealed_json()) == record


def test_facts_that_are_not_those_the_secrets_were_sealed_for_are_refused():
    record = _form_record()
    for moved in (
        {"owner": "bob"},
        {"connector_id": "acme"},
        {"visibility": "shared", "shared_with": "*"},
    ):
        with pytest.raises(ConnectionSealMismatchError, match=UUID.lower()):
            ConnectionRecord.opened(_form_record(**moved).facts(), record.to_sealed_json())


def test_only_a_revoked_connection_opens_without_its_secrets():
    ended = _form_record(state="revoked", config_values={})
    assert ConnectionRecord.opened(ended.facts(), None) == ended
    with pytest.raises(ConnectionSealMismatchError):
        ConnectionRecord.opened(_form_record().facts(), None)


def test_a_refused_secret_is_not_in_the_error():
    with pytest.raises(ValidationError) as refused:
        _record("none", access_token="plain-token")
    assert "plain-token" not in str(refused.value)
    broken = json.dumps(json.loads(_form_record().to_sealed_json()) | {"access_token": ["plain-token"]})
    with pytest.raises(ValidationError) as unread:
        ConnectionRecord.opened(_form_record().facts(), broken)
    assert "plain-token" not in str(unread.value)


def test_a_connection_record_refuses_an_unknown_key():
    with pytest.raises(ValidationError, match="nickname"):
        _form_record(nickname="files")


def test_a_connection_s_slot_is_its_connector_owner_and_visibility():
    assert slot_of(_form_record().facts()) == ConnectionSlot("local", "alice", "private")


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


def test_the_resolved_connection_carries_every_fact_and_the_credential_kept_secret():
    resolved = ResolvedConnection(
        id=UUID.lower(),
        connector_id="acme",
        connector_display_name="Acme",
        way="token",
        kind="form",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=None,
        created_at=_now(),
        credential_written_at=_now(),
        credential=ConnectionCredential(fields={"api_key": "plain-value"}),  # type: ignore[dict-item]
    )
    assert "plain-value" not in repr(resolved)
    assert resolved.credential.fields["api_key"].get_secret_value() == "plain-value"
    assert (resolved.expires_at, resolved.account_identity, resolved.details, resolved.settings) == (None, None, {}, {})
    renamed = {"connection_id": "id", "access_token_expires_at": "expires_at", "visibility": "shared"}
    ownership = set(OwnedRecord.model_fields) - {"owner", "visibility"}
    facts = {renamed.get(name, name) for name in set(ConnectionFacts.model_fields) - ownership}
    assert set(ResolvedConnection.model_fields) - {"credential"} == facts


# -- request models -----------------------------------------------------------


def test_the_start_body_names_a_connector_and_a_way():
    body = StartConnectRequest(connector_id="acme", way="signin")
    assert body.fields == {}
    with pytest.raises(ValidationError, match="way"):
        StartConnectRequest.model_validate({"connector_id": "acme"})
    with pytest.raises(ValidationError, match="extra"):
        StartConnectRequest.model_validate({"connector_id": "acme", "way": "signin", "alias": "x"})


def test_the_confirm_body_names_the_ask():
    assert ConfirmAskRequest(ask="a1").ask == "a1"
    with pytest.raises(ValidationError, match="ask"):
        ConfirmAskRequest.model_validate({})


def test_the_reconnect_body_takes_a_way_its_fields_and_a_return_url():
    body = ReconnectRequest(way="token", fields={"api_key": "v"}, return_url="/done")
    assert body.way == "token"


def test_both_bodies_name_the_ask_the_flow_completes_or_none():
    assert StartConnectRequest(connector_id="acme", way="signin").ask is None
    assert ReconnectRequest().ask is None
    assert StartConnectRequest(connector_id="acme", way="signin", ask="a1").ask == "a1"
    assert ReconnectRequest(ask="a1").ask == "a1"


def test_a_form_flow_s_answer_is_the_record_with_the_ask_s_outcome_absent_where_none():
    record = ConnectionFlowView(
        connection_id="c1",
        connector_id="acme",
        connector_display_name="Acme",
        way="token",
        kind="form",
        owner="alice",
        owner_display_name="Alice",
        visibility="private",
        state="connected",
        unavailable=None,
        holds_slot=True,
        enabled_sub_services=[],
        granted_scopes=[],
        created_at=datetime.now(UTC),
        credential_written_at=datetime.now(UTC),
        ask_held="bind the account first",
    )
    assert (record.ask_held, record.ask_confirm, record.ask_closed) == ("bind the account first", None, None)
    assert record.values is None
    assert ConnectAskOutcome().model_dump(exclude_none=True) == {}


def test_a_hold_carries_the_text_the_person_reads():
    hold = ConnectAskHold("bind the account first")
    assert hold.text == str(hold) == "bind the account first"


def test_a_confirm_carries_the_text_the_person_says_yes_to():
    question = ConnectAskConfirm("move the line to this account?")
    assert question.text == str(question) == "move the line to this account?"
    assert not ConnectAsk(ask_id="a1", session_id="s1", addressee="alice").confirm


def test_a_disconnect_answers_the_vendor_s_word_and_its_status_where_it_answered():
    assert DisconnectResponse(connection_id="c1", vendor_revocation="skipped").vendor_status is None
    with pytest.raises(ValidationError):
        DisconnectResponse.model_validate({"connection_id": "c1", "vendor_revocation": "success"})


def test_the_sub_services_patch_is_bounded():
    assert PatchSubServicesRequest(enabled_sub_services=[f"s{i}" for i in range(64)])
    with pytest.raises(ValidationError, match="at most 64"):
        PatchSubServicesRequest(enabled_sub_services=[f"s{i}" for i in range(65)])
    with pytest.raises(ValidationError, match="at least 1"):
        PatchSubServicesRequest(enabled_sub_services=[])


# -- errors -------------------------------------------------------------------


def test_the_missing_client_error_names_the_sign_in_and_who_sets_its_credentials():
    exc = ConnectorClientRequiredError("remote", issuer="https://auth.example.invalid", who="an administrator")
    text = (
        "the sign-in at https://auth.example.invalid needs client credentials: "
        "an administrator sets them on the connector"
    )
    assert (exc.connector_id, str(exc)) == ("remote", text)
    detailed = ConnectorClientRequiredError("remote", issuer="https://auth.example.invalid", who="alice", detail="gone")
    assert str(detailed).endswith("alice sets them on the connector (gone)")
    assert error_kind(exc) is ErrorKind.UNAVAILABLE


def test_a_connector_out_of_reach_is_not_there():
    exc = ConnectorOutOfReachError("acme")
    assert str(exc) == "connector acme is not yours or does not exist"
    assert error_kind(exc) is ErrorKind.NOT_FOUND


def test_a_taken_slot_names_its_owner_only_where_it_is_private():
    private = ConnectionSlotTakenError(ConnectionSlot("acme", "alice", "private"))
    assert str(private) == "connector 'acme' already holds a private connection of 'alice'"
    shared = ConnectionSlotTakenError(ConnectionSlot("acme", "alice", "shared"))
    assert str(shared) == "connector 'acme' already holds a shared connection"


def test_a_taken_account_is_named():
    assert str(ConnectionAccountTakenError("acct-1")) == "acct-1 is already connected"


def test_a_resolver_refusal_is_bad_input():
    assert error_kind(ConnectionRefusedByResolverError("connector acme is not installed")) is ErrorKind.BAD_INPUT
