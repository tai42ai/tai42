"""What a connect reads from the filled fields, and what a disconnect answers."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from tai42_contract.connectors import ConnectionRecord
from tai42_contract.connectors.steps import StepRefusal

from tai42_channel_twilio.connection_steps import TWILIO_CONNECTION_STEPS

_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _fields(number: str) -> dict[str, SecretStr]:
    return {
        "account_sid": SecretStr("AC2"),
        "auth_token": SecretStr("second-token"),
        "from_number": SecretStr(number),
    }


@pytest.mark.parametrize(
    ("typed", "identity"),
    [
        ("+15550000009", "+15550000009"),
        ("whatsapp:+15550000009", "whatsapp:+15550000009"),
        ("+1 (555) 000-0009", "+15550000009"),
        ("whatsapp: +1.555.000.0009", "whatsapp:+15550000009"),
        ("WhatsApp:+15550000009", "whatsapp:+15550000009"),
        ("55512", "55512"),
    ],
)
async def test_verify_answers_the_number_as_twilio_writes_it_and_asks_twilio_nothing(fake_httpx, typed, identity):
    assert TWILIO_CONNECTION_STEPS.verify is not None

    account = await TWILIO_CONNECTION_STEPS.verify("paste", _fields(typed))

    assert account is not None
    assert (account.identity, account.details) == (identity, {"account_sid": "AC2"})
    assert fake_httpx.calls == []


@pytest.mark.parametrize("typed", ["15550000009", "whatsapp:15550000009", "whatsapp:55512", "+0555000", "Acme"])
async def test_verify_refuses_a_number_twilio_would_write_otherwise(typed):
    assert TWILIO_CONNECTION_STEPS.verify is not None

    with pytest.raises(StepRefusal, match=r"with \+ and its country code"):
        await TWILIO_CONNECTION_STEPS.verify("paste", _fields(typed))


async def test_revoke_answers_skipped_and_asks_twilio_nothing(fake_httpx):
    assert TWILIO_CONNECTION_STEPS.revoke is not None
    connection = ConnectionRecord(
        owner="alice",
        connection_id="00000000-0000-4000-8000-000000000002",
        connector_id="twilio",
        connector_display_name="Twilio",
        way="paste",
        kind="form",
        account_identity="+15550000009",
        details={"account_sid": "AC2"},
        state="connected",
        state_text=None,
        single=None,
        created_at=_AT,
        credential_written_at=_AT,
        config_values=_fields("+15550000009"),
    )

    assert await TWILIO_CONNECTION_STEPS.revoke(connection) == "skipped"
    assert fake_httpx.calls == []


def test_a_connect_makes_no_other_act():
    assert TWILIO_CONNECTION_STEPS.exchange is None
    assert TWILIO_CONNECTION_STEPS.after_connect is None
