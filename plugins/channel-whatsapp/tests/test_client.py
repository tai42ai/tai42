"""The message builders: whom a send names, whom Meta echoes, and the number it goes out from."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelTemplate
from tai42_kit.clients.testing import queued_response

from tai42_channel_whatsapp import client
from tai42_channel_whatsapp.connection import SendingNumber

from .conftest import _MESSAGES_URL, WA_ID, FakeHttpx, _accepted

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_VENDOR_ID = "US.13491208655302741918"
_LINK = "https://cdn.example/a"

type _Send = Callable[[SendingNumber, str], Awaitable[client.SentMessage]]

_SENDS: dict[str, _Send] = {
    "text": lambda n, to: client.send_message(n, to, "hi"),
    "buttons": lambda n, to: client.send_interactive_buttons(n, to, "hi", [("a", "A")]),
    "list": lambda n, to: client.send_interactive_list(n, to, "hi", "Pick", [{"rows": [{"id": "a", "title": "A"}]}]),
    "cta_url": lambda n, to: client.send_interactive_cta_url(n, to, "hi", "Open", _LINK),
    "image": lambda n, to: client.send_image(n, to, _LINK, None),
    "document": lambda n, to: client.send_document(n, to, _LINK, None, None),
    "video": lambda n, to: client.send_video(n, to, _LINK, None),
    "audio": lambda n, to: client.send_audio(n, to, _LINK),
    "location": lambda n, to: client.send_location(n, to, 1.5, 2.5, None, None),
    "template": lambda n, to: client.send_template(n, to, ChannelTemplate(name="ping", language="en")),
    "reaction": lambda n, to: client.send_reaction(n, to, "wamid.IN", "👍"),
    "flow": lambda n, to: client.send_flow(n, to, "hi", "flow-1", "token", "FORM", {}),
}


@pytest.mark.parametrize("send", _SENDS.values(), ids=_SENDS)
async def test_a_send_to_the_vendors_id_names_it_in_recipient(
    fake_httpx: FakeHttpx, number: SendingNumber, send: _Send
):
    fake_httpx.responses.append(_accepted("wamid.1", _VENDOR_ID))

    sent = await send(number, _VENDOR_ID)

    (call,) = fake_httpx.calls
    assert (call["url"], call["json"]["messaging_product"]) == (_MESSAGES_URL, "whatsapp")
    assert call["json"]["recipient"] == _VENDOR_ID
    assert "to" not in call["json"]
    assert sent == client.SentMessage(wamid="wamid.1", wa_id=_VENDOR_ID)


@pytest.mark.parametrize("send", _SENDS.values(), ids=_SENDS)
async def test_a_send_to_a_number_names_it_in_to_as_typed(fake_httpx: FakeHttpx, number: SendingNumber, send: _Send):
    typed = "+1 (555) 999-0001"
    fake_httpx.responses.append(_accepted("wamid.1", WA_ID))

    sent = await send(number, typed)

    (call,) = fake_httpx.calls
    assert call["json"]["to"] == typed
    assert "recipient" not in call["json"]
    assert sent == client.SentMessage(wamid="wamid.1", wa_id=WA_ID)


@pytest.mark.parametrize(
    ("recipient", "is_id"),
    [
        (_VENDOR_ID, True),
        ("IL.a1B2", True),
        (f"US.{'9' * 128}", True),
        (f"US.{'9' * 129}", False),
        ("15559990001", False),
        ("+1.555.999.0001", False),
        ("USA.123", False),
        ("US.", False),
        ("US.12-3", False),
        ("US.123\n", False),
    ],
)
def test_the_vendors_id_is_two_letters_a_period_and_up_to_128_letters_and_digits(recipient: str, is_id: bool):
    assert client.is_vendor_id(recipient) is is_id


@pytest.mark.parametrize(
    ("to", "contact", "missing"),
    [(WA_ID, {"user_id": _VENDOR_ID}, "wa_id"), (_VENDOR_ID, {"wa_id": WA_ID}, "user_id"), (WA_ID, None, "wa_id")],
)
async def test_an_answer_without_the_echoed_recipient_is_refused(
    fake_httpx: FakeHttpx, number: SendingNumber, to: str, contact: dict[str, Any] | None, missing: str
):
    contacts = [] if contact is None else [contact]
    fake_httpx.responses.append(queued_response(200, json={"contacts": contacts, "messages": [{"id": "wamid.1"}]}))

    with pytest.raises(ChannelDeliveryError, match=rf"\(wamid\.1\) but returned no contact {missing}"):
        await client.send_message(number, to, "hi")


def test_the_outcome_of_a_send_to_the_vendors_id_is_addressed_by_it(number: SendingNumber):
    outcome = client.send_outcome(number, [client.SentMessage("wamid.1", _VENDOR_ID)])

    assert (outcome.our_identity, outcome.address) == (number.phone_number_id, _VENDOR_ID)


@pytest.mark.parametrize("mark", [client.mark_read, client.mark_read_typing])
async def test_a_read_mark_goes_out_from_the_number(fake_httpx: FakeHttpx, number: SendingNumber, mark):
    await mark(number, "wamid.IN")

    (call,) = fake_httpx.typing_calls
    assert (call["url"], call["json"]["message_id"]) == (_MESSAGES_URL, "wamid.IN")
    assert call["headers"] == {"Authorization": "Bearer test-access-token"}
