"""``react_to_message``: Meta's reaction message, the number it goes out from, and Meta's refusals."""

from __future__ import annotations

import traceback

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError, MessageReaction
from tai42_kit.clients.testing import queued_response

from tai42_channel_whatsapp.channel import WhatsAppChannel

from .conftest import _MESSAGES_URL, PHONE_NUMBER_ID, WA_ID, FakeHttpx, _accepted, make_connection

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_OTHER_PHONE_NUMBER_ID = "20000000000002"


def _reaction(sender_identity: str = PHONE_NUMBER_ID) -> MessageReaction:
    return MessageReaction(recipient=WA_ID, sender_identity=sender_identity, medium_message_id="wamid.IN", emoji="👍")


def test_the_channel_advertises_message_reactions():
    assert WhatsAppChannel.supports_message_reactions is True


async def test_a_reaction_goes_out_as_metas_reaction_message(fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted("wamid.REACTION", WA_ID))

    await WhatsAppChannel().react_to_message(_reaction())

    (call,) = fake_httpx.calls
    assert call["url"] == _MESSAGES_URL
    assert call["json"] == {
        "messaging_product": "whatsapp",
        "to": WA_ID,
        "type": "reaction",
        "reaction": {"message_id": "wamid.IN", "emoji": "👍"},
    }


async def test_a_reaction_goes_out_from_the_number_it_names(stub_app, fake_httpx: FakeHttpx):
    stub_app.connectors.hold(make_connection("conn-other", _OTHER_PHONE_NUMBER_ID))
    fake_httpx.responses.append(_accepted("wamid.REACTION", WA_ID))

    await WhatsAppChannel().react_to_message(_reaction(_OTHER_PHONE_NUMBER_ID))

    (call,) = fake_httpx.calls
    assert call["url"] == f"https://graph.facebook.com/v23.0/{_OTHER_PHONE_NUMBER_ID}/messages"


async def test_an_invalid_value_is_an_input_error_with_metas_code(fake_httpx: FakeHttpx):
    error = {
        "code": 131009,
        "message": "(#131009) typed-by-a-person is not valid",
        "error_data": {"messaging_product": "whatsapp", "details": "typed-by-a-person"},
    }
    fake_httpx.responses.append(queued_response(400, json={"error": error}))

    with pytest.raises(ChannelInputError) as raised:
        await WhatsAppChannel().react_to_message(_reaction())

    assert str(raised.value) == "WhatsApp rejected the reaction message: HTTP 400: code=131009"
    assert "typed-by-a-person" not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(400, 100, False), (400, 131047, False), (400, 131056, True), (500, 131000, True)],
    ids=["parameter", "closed_window", "pair_rate", "vendor_fault"],
)
async def test_any_other_refusal_is_a_delivery_error(fake_httpx: FakeHttpx, status: int, code: int, retryable: bool):
    fake_httpx.responses.append(queued_response(status, json={"error": {"code": code, "message": "refused"}}))

    with pytest.raises(ChannelDeliveryError, match=f"code={code}") as raised:
        await WhatsAppChannel().react_to_message(_reaction())

    assert raised.value.retryable is retryable
