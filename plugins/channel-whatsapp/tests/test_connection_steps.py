"""The connector's steps: the number read before any record is kept, the sign-up's exchange, and the setup at Meta."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr, ValidationError
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, ExternalCredential, StepRefusal
from tai42_kit.clients.testing import queued_response
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp.connection import WhatsAppConnectionOwn
from tai42_channel_whatsapp.connection_steps import CONNECTION_STEPS, after_connect, exchange, revoke, verify

from .conftest import (
    ACCESS_TOKEN,
    APP_SECRET,
    CONNECTION_ID,
    MOUNT_BASE,
    PHONE_NUMBER_ID,
    PUBLIC_URL,
    VERIFY_TOKEN,
    WABA_ID,
    FakeHttpx,
    _StubApp,
)

_API = "https://graph.facebook.com/v23.0"
_DISPLAY = "+1 555-111-2222"
_PIN = SecretStr("123456")
_NUMBER_READ = {
    "url": f"{_API}/{PHONE_NUMBER_ID}",
    "params": {"fields": "id,display_phone_number,is_on_biz_app"},
    "headers": {"Authorization": f"Bearer {ACCESS_TOKEN}"},
}
_ACCOUNT = Account(identity=PHONE_NUMBER_ID, details={"waba_id": WABA_ID, "display_phone_number": _DISPLAY})
_EXTRAS = {"phone_number_id": PHONE_NUMBER_ID, "messaging_account_ids": WABA_ID}
_KEY_PEM = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    .decode()
)


@pytest.fixture(autouse=True)
def _env(whatsapp_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_ID", "app-1")
    monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", _KEY_PEM)
    reset_all_settings()


def _number(**changes: Any) -> httpx.Response:
    return queued_response(
        200,
        json={"id": PHONE_NUMBER_ID, "display_phone_number": _DISPLAY, "is_on_biz_app": False} | changes,
    )


def _refused(message: str, *, status: int = 400, code: int = 100) -> httpx.Response:
    return queued_response(status, json={"error": {"code": code, "message": message}})


async def _paste() -> Account:
    return await verify(
        "paste",
        {
            "phone_number_id": SecretStr(PHONE_NUMBER_ID),
            "waba_id": SecretStr(WABA_ID),
            "access_token": SecretStr(ACCESS_TOKEN),
            "pin": _PIN,
        },
    )


async def _sign_up() -> ExternalCredential:
    return await exchange("code-1", _EXTRAS, {"pin": _PIN}, None)


def _record() -> ConnectionRecord:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return ConnectionRecord(
        connection_id=CONNECTION_ID,
        connector_id="whatsapp",
        connector_display_name="WhatsApp",
        way="signup",
        kind="external",
        owner="alice",
        account_identity=PHONE_NUMBER_ID,
        details=dict(_ACCOUNT.details),
        state="connected",
        single=None,
        created_at=at,
        credential_written_at=at,
        config_values={"access_token": SecretStr(ACCESS_TOKEN), "pin": _PIN},
    )


async def test_the_pasted_values_are_read_back_as_the_account(fake_httpx: FakeHttpx):
    fake_httpx.get_responses.append(_number())

    assert await _paste() == _ACCOUNT

    assert fake_httpx.get_calls == [_NUMBER_READ]
    assert fake_httpx.calls == []


@pytest.mark.parametrize("before_expiry", [None, 5_184_000])
async def test_the_code_is_exchanged_for_the_token_and_the_number_is_read_with_it(
    fake_httpx: FakeHttpx, before_expiry: int | None
):
    grant: dict[str, Any] = {"access_token": ACCESS_TOKEN, "token_type": "bearer"}
    if before_expiry is not None:
        grant["expires_in"] = before_expiry
    fake_httpx.get_responses += [queued_response(200, json=grant), _number()]
    started = datetime.now(UTC)

    credential = await _sign_up()

    assert fake_httpx.get_calls == [
        {
            "url": f"{_API}/oauth/access_token",
            "params": {"client_id": "app-1", "client_secret": APP_SECRET, "code": "code-1"},
            "headers": {},
        },
        _NUMBER_READ,
    ]
    assert credential.access_token is None
    assert {key: value.get_secret_value() for key, value in credential.fields.items()} == {"access_token": ACCESS_TOKEN}
    assert credential.account == _ACCOUNT
    if before_expiry is None:
        assert credential.expires_at is None
    else:
        life = timedelta(seconds=before_expiry)
        assert credential.expires_at is not None
        assert started + life <= credential.expires_at <= datetime.now(UTC) + life


async def test_a_reconnect_reads_the_connections_own_number_whatever_number_was_picked(fake_httpx: FakeHttpx):
    fake_httpx.get_responses += [
        queued_response(200, json={"access_token": ACCESS_TOKEN}),
        _number(display_phone_number="+1 555-111-3333"),
    ]
    picked = {"phone_number_id": "PN-200", "messaging_account_ids": "WABA-200"}

    credential = await exchange("code-1", picked, {"pin": _PIN}, _ACCOUNT)

    assert fake_httpx.get_calls[1:] == [_NUMBER_READ]
    assert credential.fields["access_token"].get_secret_value() == ACCESS_TOKEN
    assert credential.account == Account(
        identity=PHONE_NUMBER_ID, details={"waba_id": WABA_ID, "display_phone_number": "+1 555-111-3333"}
    )


@pytest.mark.parametrize(
    "extras",
    [
        {"phone_number_id": PHONE_NUMBER_ID, "messaging_account_ids": f"{WABA_ID},WABA-200"},
        {"phone_number_id": PHONE_NUMBER_ID, "messaging_account_ids": ""},
        {"phone_number_id": PHONE_NUMBER_ID},
        {"phone_number_id": "", "messaging_account_ids": WABA_ID},
        {"messaging_account_ids": WABA_ID},
    ],
)
async def test_a_sign_up_without_one_number_and_one_account_is_refused_before_the_code_is_spent(
    fake_httpx: FakeHttpx, extras: dict[str, str]
):
    with pytest.raises(StepRefusal) as refused:
        await exchange("code-1", extras, {"pin": _PIN}, None)

    assert refused.value.text == (
        "The sign-up did not hand back one number and its one messaging account. Connect the number by entering "
        "its values yourself."
    )
    assert fake_httpx.get_calls == []


@pytest.mark.parametrize("named", [_DISPLAY, None])
@pytest.mark.parametrize("way", ["paste", "signup"])
async def test_a_number_still_in_the_business_app_is_refused_on_either_way(
    fake_httpx: FakeHttpx, way: str, named: str | None
):
    number = _number(is_on_biz_app=True, display_phone_number=named)
    act: Callable[[], Awaitable[Any]] = _paste
    if way == "signup":
        fake_httpx.get_responses.append(queued_response(200, json={"access_token": ACCESS_TOKEN}))
        act = _sign_up
    fake_httpx.get_responses.append(number)

    with pytest.raises(StepRefusal) as refused:
        await act()

    assert refused.value.text == (
        f"{named or PHONE_NUMBER_ID}: this number is still in use in the WhatsApp Business app. Take it out of the "
        "app first — back up its chats before: Meta deletes them with the account there — or use another number."
    )


@pytest.mark.parametrize("act", [_paste, _sign_up])
async def test_metas_refusal_of_the_first_read_is_the_steps_in_metas_text(
    stub_app: _StubApp, fake_httpx: FakeHttpx, act: Callable[[], Awaitable[Any]]
):
    fake_httpx.get_responses.append(_refused("Error validating access token", status=401, code=190))

    with pytest.raises(StepRefusal) as refused:
        await act()

    assert refused.value.text == "Error validating access token"
    assert stub_app.connectors.error_writes == []


@pytest.mark.parametrize("act", [_paste, _sign_up])
@pytest.mark.parametrize("failure", [httpx.ConnectError("no route"), _refused("try later", status=503)])
async def test_a_failure_that_may_pass_is_no_refusal(
    fake_httpx: FakeHttpx, act: Callable[[], Awaitable[Any]], failure: httpx.Response | Exception
):
    fake_httpx.get_responses.append(failure)

    with pytest.raises(ChannelDeliveryError):
        await act()


@pytest.mark.parametrize("setting", ["APP_ID", "APP_SECRET"])
async def test_an_exchange_without_the_apps_settings_names_the_unset_one(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx, setting: str
):
    monkeypatch.delenv(f"CHANNEL_WHATSAPP_{setting}")
    reset_all_settings()

    with pytest.raises(StepRefusal, match=f"set CHANNEL_WHATSAPP_{setting}"):
        await _sign_up()

    assert fake_httpx.get_calls == []


async def test_the_setup_subscribes_registers_and_gives_the_forms_key_in_order_and_again(fake_httpx: FakeHttpx):
    fake_httpx.responses += [queued_response(200, json={"success": True}) for _ in range(6)]

    await after_connect(_record())
    await after_connect(_record())

    first, second = fake_httpx.calls[:3], fake_httpx.calls[3:]
    assert first == second
    subscribe, register, key = first
    assert (subscribe["url"], subscribe["json"]) == (
        f"{_API}/{WABA_ID}/subscribed_apps",
        {"override_callback_uri": f"{PUBLIC_URL}{MOUNT_BASE}/inbound", "verify_token": VERIFY_TOKEN},
    )
    assert (register["url"], register["json"]) == (
        f"{_API}/{PHONE_NUMBER_ID}/register",
        {"messaging_product": "whatsapp", "pin": "123456"},
    )
    assert key["url"] == f"{_API}/{PHONE_NUMBER_ID}/whatsapp_business_encryption"
    assert {call["headers"]["Authorization"] for call in first} == {f"Bearer {ACCESS_TOKEN}"}


async def test_the_setup_without_a_forms_key_subscribes_and_registers(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx
):
    monkeypatch.delenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY")
    reset_all_settings()
    fake_httpx.responses += [queued_response(200, json={"success": True}) for _ in range(2)]

    await after_connect(_record())

    assert [call["url"].rsplit("/", 1)[-1] for call in fake_httpx.calls] == ["subscribed_apps", "register"]


@pytest.mark.parametrize("accepted", [0, 1, 2])
async def test_a_refused_act_ends_the_setup_in_metas_text(stub_app: _StubApp, fake_httpx: FakeHttpx, accepted: int):
    fake_httpx.responses += [queued_response(200, json={"success": True}) for _ in range(accepted)]
    fake_httpx.responses.append(_refused("too many attempts for this phone number", code=133016))

    with pytest.raises(StepRefusal) as refused:
        await after_connect(_record())

    assert refused.value.text == "too many attempts for this phone number"
    assert len(fake_httpx.calls) == accepted + 1
    assert stub_app.connectors.error_writes == []


async def test_a_setup_without_a_public_address_is_refused_before_any_call(stub_app: _StubApp, fake_httpx: FakeHttpx):
    stub_app.http.public_url = None

    with pytest.raises(StepRefusal, match="set TAI_PUBLIC_BASE_URL"):
        await after_connect(_record())

    assert fake_httpx.calls == []


async def test_a_setup_without_the_verify_token_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx
):
    monkeypatch.delenv("CHANNEL_WHATSAPP_VERIFY_TOKEN")
    reset_all_settings()

    with pytest.raises(StepRefusal, match="set CHANNEL_WHATSAPP_VERIFY_TOKEN"):
        await after_connect(_record())

    assert fake_httpx.calls == []


async def test_a_let_go_connection_is_answered_skipped_with_no_call(fake_httpx: FakeHttpx):
    assert await revoke(_record()) == "skipped"
    assert (fake_httpx.calls, fake_httpx.get_calls) == ([], [])


def test_the_connector_fills_the_four_steps():
    steps = CONNECTION_STEPS
    assert (steps.verify, steps.exchange, steps.after_connect, steps.revoke) == (
        verify,
        exchange,
        after_connect,
        revoke,
    )


def test_a_number_may_set_its_contact_window_and_its_media():
    shape = CONNECTION_STEPS.connection_settings
    assert shape is WhatsAppConnectionOwn
    assert list(shape.model_fields) == ["template_contact_window_days", "media"]


@pytest.mark.parametrize(
    "refused", [{"template_contact_window_days": -1}, {"dedupe_ttl": 5}, {"media": None}, {"media": {"unknown": 1}}]
)
def test_what_a_number_may_not_set_is_refused(refused: dict[str, Any]):
    with pytest.raises(ValidationError):
        WhatsAppConnectionOwn.model_validate(refused)


def test_a_numbers_media_is_held_to_the_rules_of_the_media_settings():
    check = CONNECTION_STEPS.check_connection_settings
    assert check is not None
    check(WhatsAppConnectionOwn())
    check(WhatsAppConnectionOwn.model_validate({"media": {"max_image_bytes": 10}}))
    check(WhatsAppConnectionOwn.model_validate({"media": {"document_mime_allowlist": ["application/pdf"]}}))

    with pytest.raises(ValueError, match="image/not-a-type"):
        check(WhatsAppConnectionOwn.model_validate({"media": {"image_mime_allowlist": ["image/not-a-type"]}}))
