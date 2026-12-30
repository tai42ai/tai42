"""The forms key's registration on a number: the public key derived from the deployment's private key."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from tai42_kit.clients.testing import queued_response
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp.flow_crypto import public_key_pem
from tai42_channel_whatsapp.provisioning import provision_flow_encryption

from .conftest import PHONE_NUMBER_ID, FakeHttpx

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TOKEN = SecretStr("number-token")


def _private_pem(encryption: serialization.KeySerializationEncryption) -> str:
    return _KEY.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    ).decode()


@pytest.fixture(autouse=True)
def _env(whatsapp_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE", raising=False)
    reset_all_settings()


@pytest.mark.parametrize("passphrase", [None, "key-passphrase"])
async def test_the_derived_public_key_is_registered_with_the_numbers_token(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx, passphrase: str | None
):
    if passphrase is None:
        pem = _private_pem(serialization.NoEncryption())
    else:
        pem = _private_pem(serialization.BestAvailableEncryption(passphrase.encode()))
        monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE", passphrase)
    monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", pem)
    reset_all_settings()
    fake_httpx.responses.append(queued_response(200, json={"success": True}))

    await provision_flow_encryption(PHONE_NUMBER_ID, _TOKEN)

    (call,) = fake_httpx.calls
    assert call["url"] == f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/whatsapp_business_encryption"
    assert call["json"] == {"business_public_key": public_key_pem(_KEY)}
    assert call["headers"] == {"Authorization": "Bearer number-token"}


async def test_with_no_key_set_nothing_is_registered(fake_httpx: FakeHttpx):
    await provision_flow_encryption(PHONE_NUMBER_ID, _TOKEN)

    assert fake_httpx.calls == []


async def test_an_unreadable_key_is_refused_before_any_call(monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx):
    monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", "not a key")
    reset_all_settings()

    with pytest.raises(ValueError, match="not a readable PEM private key"):
        await provision_flow_encryption(PHONE_NUMBER_ID, _TOKEN)

    assert fake_httpx.calls == []
