"""The connection steps' values: what a step answers, and how it refuses."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from tai42_contract.connectors import Account, ConnectionSteps, ExternalCredential, StepRefusal


def test_an_account_may_have_no_identity():
    assert Account().model_dump() == {"identity": None, "details": {}}
    with pytest.raises(ValidationError, match="extra"):
        Account.model_validate({"name": "x"})


def test_an_external_credential_names_its_account_and_keeps_its_values_secret():
    credential = ExternalCredential(
        access_token=SecretStr("tok-AAAA"),
        expires_at=datetime(2026, 1, 1, tzinfo=UTC),
        fields={"cert": SecretStr("cert-BBBB")},
        account=Account(identity="acct-1", details={"region": "eu"}),
    )
    for secret in ("tok-AAAA", "cert-BBBB"):
        assert secret not in repr(credential)
    bare = ExternalCredential(account=Account())
    assert (bare.access_token, bare.expires_at, bare.fields) == (None, None, {})
    with pytest.raises(ValidationError, match="account"):
        ExternalCredential.model_validate({})


def test_an_external_credential_s_expiry_is_timezone_aware():
    with pytest.raises(ValidationError, match="timezone"):
        ExternalCredential(expires_at=datetime(2026, 1, 1), account=Account())


def test_a_refusal_carries_the_text_the_person_reads():
    refusal = StepRefusal("the token was refused")
    assert refusal.text == str(refusal) == "the token was refused"


def test_every_step_is_optional():
    steps = ConnectionSteps()
    assert (steps.verify, steps.exchange, steps.after_connect, steps.revoke) == (None, None, None, None)
    assert (steps.connection_settings, steps.check_connection_settings) == (None, None)


def test_a_connector_s_steps_carry_the_shape_of_a_connection_s_settings_and_their_check():
    class Own(BaseModel):
        max_items: int | None = None

    def check(settings: Own) -> None:
        raise ValueError(f"{settings.max_items} is too many")

    steps = ConnectionSteps(connection_settings=Own, check_connection_settings=check)
    assert steps.connection_settings is Own
    assert steps.check_connection_settings is check
