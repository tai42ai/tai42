"""A Twilio number's connection: the number a person types, and the credential every call and signature of it stands on.

The number is kept as Twilio writes it, over SMS or over WhatsApp, and Twilio is not asked at the connect. A
message is signed under the auth token of the number it came to, and is answered from that number with that
token; the message's statuses come to the number's own address, signed the same, and each counts. A credential
Twilio refuses, at a send or at the probe's read, takes the number out of use: its owner is told, its door
refuses, and a reconnect serves it again. A number's own limit on a picture's size stands over the installation's.
The number tools stand on the same connection.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest
from fastmcp.client.client import CallToolResult

from tai42_e2e.channel_doors import TWILIO_INBOUND_PATH, post_inbound, twilio_status_path
from tai42_e2e.channel_stubs import TINY_PNG, FakeTwilio, MediaBlob, VendorAnswer
from tai42_e2e.channel_stubs.twilio import NUMBERS_PER_PAGE
from tai42_e2e.connections import (
    connection_view,
    connections_of,
    connector_directory,
    reconnect,
    refused_connect,
    start_connect,
    told_out_of_use,
)
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, channel_account_fields
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.session_log import turn_tool_call
from tai42_e2e.session_setup import INPUT_CALLS, close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as, refusal_text, result_map

from ._vendor_accounts import (
    REPORTS_OF_ONE_MESSAGE,
    answering_route,
    assert_each_report_counts,
    assert_own_image_limit_counts,
    display_name,
)

pytestmark = [
    pytest.mark.leg("mock", "twilio"),
    pytest.mark.needs(
        "kind:connectors", "kind:channels:twilio", "helper:channel-fake:twilio", "topology:replicas", "mutable"
    ),
]

_CONNECTOR = "twilio"
_LISTING_TOOL = "list_twilio_numbers"
_PROBE_INTERVAL = "CHANNELS_PROBE_INTERVAL_SECONDS"
# The most the door reads of one post.
_BODY_BYTES_MAX = 1024 * 1024
_ANSWERING = pytest.mark.needs(
    "kind:identity", "probe-tools", "setting:conversations:redis", "setting:seeded-access-control"
)
_REFUSED_CREDENTIAL = VendorAnswer({"code": 20003, "message": "Authenticate", "status": 401}, 401)
_REFUSED_RECIPIENT = VendorAnswer({"code": 21610, "message": "Attempt to send to unsubscribed recipient"}, 400)
_REFUSED_TEXT = "code=20003 message='Authenticate' status=401"


def _values(uniq: Callable[[str], str], from_number: str) -> dict[str, str]:
    return {
        "account_sid": f"AC{uniq('sid').replace('_', '')}",
        "auth_token": uniq("token"),
        "from_number": from_number,
    }


async def _pasted(api: ApiClient, values: dict[str, str]) -> str:
    return str((await start_connect(api, _CONNECTOR, way="paste", fields=values))["connection_id"])


def _message(stack: TaiStack, fake: FakeTwilio, *, to: str, person: str, text: str, auth_token: str) -> SignedInbound:
    return fake.build_inbound(
        auth_token=auth_token,
        public_url=f"{stack.origin(stack.port_b)}{TWILIO_INBOUND_PATH}",
        twilio_number=to,
        human_number=person,
        text=text,
    )


async def _post_status(
    stack: TaiStack, fake: FakeTwilio, number: str, sid: str, auth_token: str, *, status: str = "delivered"
) -> httpx.Response:
    path = twilio_status_path(number)
    url = f"{stack.origin(stack.port_b)}{path}"
    signed = fake.build_status(auth_token=auth_token, public_url=url, message_sid=sid, status=status)
    return await post_inbound(stack, path, signed)


@pytest.mark.parametrize(
    ("typed", "kept"),
    [("+1 (650) {0}-{1}", "+1650{0}{1}"), ("WhatsApp: +1.650.{0}.{1}", "whatsapp:+1650{0}{1}")],
    ids=["sms", "whatsapp"],
)
async def test_a_typed_number_is_kept_as_twilio_writes_it(
    typed: str,
    kept: str,
    media_bridge_stack: tuple[TaiStack, str],
    fake_twilio: FakeTwilio,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    digits = fresh_digits(3), fresh_digits(4)
    values = _values(uniq, typed.format(*digits))

    made = await start_connect(api, _CONNECTOR, way="paste", fields=values)

    assert (made["account_identity"], made["state"]) == (kept.format(*digits), "connected"), made
    assert made["details"] == {"account_sid": values["account_sid"]}
    ended = await api.delete(f"/api/connections/{made['connection_id']}")
    assert ended["vendor_revocation"] == "skipped", ended
    assert [call for call in fake_twilio.calls.made if call.credential == values["auth_token"]] == []


async def test_the_form_asks_for_the_account_and_a_number_and_refuses_one_twilio_never_writes(
    media_bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)

    listed = (await connector_directory(api))[_CONNECTOR]
    assert (listed["cardinality"], listed["noun"]) == ("many", {"one": "number", "many": "numbers"})
    assert listed["details_labels"] == [{"key": "account_sid", "label": "Account SID"}]
    (way,) = listed["ways"]
    assert (way["id"], way["label"], way["kind"]) == ("paste", "Enter the values yourself", "form")
    from_label = (
        "From number: the Twilio number people text, as +15550001111; a WhatsApp sender as whatsapp:+15550001111"
    )
    assert [(field["key"], field["label"], field["secret"]) for field in way["fields"]] == [
        ("account_sid", "Account SID", False),
        ("auth_token", "Auth Token", True),
        ("from_number", from_label, False),
    ]

    refused = await refused_connect(api, _CONNECTOR, "paste", _values(uniq, f"650{fresh_digits(7)}"))

    asked = "Enter the number with + and its country code, as +15550001111 or whatsapp:+15550001111."
    assert refused == (400, f"{await display_name(api, _CONNECTOR)}: {asked}")


@pytest.mark.needs("kind:interactions", "setting:tool:ask", "setting:tool:notify_user")
@pytest.mark.parametrize(("tool", "words"), [("notify_user", "message"), ("ask", "question")])
async def test_a_send_that_names_no_sender_needs_a_default_number(
    tool: str,
    words: str,
    media_bridge_stack: tuple[TaiStack, str],
    fake_twilio: FakeTwilio,
    uniq: Callable[[str], str],
) -> None:
    stack, root = media_bridge_stack
    text = uniq("from-no-number")

    refused = await call_as(
        stack, root, tool, {words: text, "channel": "twilio", "recipient": BRIDGE_TWILIO_CLIENT}, port=stack.port_a
    )

    assert "Twilio channel is not configured: set CHANNEL_TWILIO_DEFAULT_CONNECTION." in refusal_text(refused)
    assert fake_twilio.sends_matching(text) == []
    assert not await is_pending(stack, stack.port_a, root, text)


@pytest.mark.needs("setting:twilio-tools")
async def test_the_number_tools_read_and_point_the_numbers_of_the_connections_account(
    media_bridge_stack: tuple[TaiStack, str], fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack, root = media_bridge_stack
    values = _values(uniq, f"+1650{fresh_digits(7)}")
    account, token = values["account_sid"], values["auth_token"]
    connection_id = await _pasted(stack.api(port=stack.port_a), values)
    # More than one page of them, and another account's beside.
    numbers = [dict(fake_twilio.add_number(account, f"+1650{fresh_digits(7)}")) for _ in range(NUMBERS_PER_PAGE + 1)]
    fake_twilio.add_number(uniq("AC"), f"+1650{fresh_digits(7)}")

    async def called(tool: str, **arguments: str) -> CallToolResult:
        answered = await call_as(stack, root, tool, {"connection": connection_id, **arguments}, port=stack.port_a)
        assert not answered.is_error, answered.content
        return answered

    assert (await called(_LISTING_TOOL)).structured_content == {"result": numbers}
    number, url = numbers[-1], f"https://acme.example/{uniq('sms')}"
    pointed = {"sid": number["sid"], "phone_number": number["phone_number"], "sms_url": url}
    changed = await called("set_twilio_number_webhook", phone_number_sid=number["sid"], sms_url=url)
    assert result_map(changed) == pointed
    read = await called("get_twilio_number_webhook", phone_number_sid=number["sid"])
    assert result_map(read) == {**pointed, "sms_method": "POST"}
    calls = fake_twilio.calls.named("IncomingPhoneNumbers", token)
    assert [call.payload["account_sid"] for call in calls] == [account] * 4


@pytest.mark.needs(
    "kind:identity",
    "setting:agent-kind:e2e-fake-kind",
    "setting:seeded-access-control",
    "setting:twilio-tools",
)
async def test_a_shared_template_s_turn_is_told_to_connect_a_number_and_runs_on(
    media_bridge_stack: tuple[TaiStack, str], fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    making, api = maker.api(stack.base_url()), sharee.api(stack.base_url())
    # The template's owner has a number: a call through what they share uses none of it.
    await _pasted(making, _values(uniq, f"+1650{fresh_digits(7)}"))
    agent = await template(making, uniq, tools=[_LISTING_TOOL], kind_settings=INPUT_CALLS)
    await making.post(f"/api/agents/{agent}/share", json={"with": [sharee.owner_id]})
    session_id = await opened(api, agent)

    refused = await turn_tool_call(api, session_id, _LISTING_TOOL)

    assert refused["ok"] is False
    assert f"you have no number for {await display_name(api, _CONNECTOR)}: connect it" in refused["error"]
    values = _values(uniq, f"+1650{fresh_digits(7)}")
    number = fake_twilio.add_number(values["account_sid"], values["from_number"])
    await _pasted(api, values)
    called = await turn_tool_call(api, session_id, _LISTING_TOOL)
    assert (called["ok"], called["error"]) == (True, None), called
    assert number["sid"] in json.dumps(called["result"])
    await close(api, session_id)


@_ANSWERING
async def test_each_number_stands_on_its_own_credential(
    media_bridge_stack: tuple[TaiStack, str], fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    # One number over SMS and over WhatsApp is two accounts.
    number, person = f"+1650{fresh_digits(7)}", f"+1650{fresh_digits(7)}"
    sms, whatsapp = _values(uniq, number), _values(uniq, f"whatsapp:{number}")
    for values, other, sender in ((sms, whatsapp, person), (whatsapp, sms, f"whatsapp:{person}")):
        await answering_route(api, uniq, "twilio", await _pasted(api, values))
        address, token = values["from_number"], values["auth_token"]
        text = uniq("to-its-number")
        fake_twilio.receipts.withhold(text)

        def message(auth_token: str, to: str = address, sender: str = sender, text: str = text) -> SignedInbound:
            return _message(stack, fake_twilio, to=to, person=sender, text=text, auth_token=auth_token)

        forged = await post_inbound(stack, TWILIO_INBOUND_PATH, message(other["auth_token"]))
        assert (forged.status_code, forged.text) == (401, "signature verification failed")
        nobodys = f"+1650{fresh_digits(7)}"
        unserved = await post_inbound(stack, TWILIO_INBOUND_PATH, message(token, to=nobodys))
        assert (unserved.status_code, unserved.text) == (401, "signature verification failed")
        unowned = await _post_status(stack, fake_twilio, nobodys, uniq("sid"), token)
        assert (unowned.status_code, unowned.text) == (401, "signature verification failed")
        oversized = message(token, text="x" * _BODY_BYTES_MAX)
        over = await post_inbound(stack, TWILIO_INBOUND_PATH, oversized)
        assert (over.status_code, over.text) == (413, "payload too large")
        served = await post_inbound(stack, TWILIO_INBOUND_PATH, message(token))
        assert served.status_code == 204, served.text

        sent = await wait_one_send(fake_twilio, text)
        assert (sent["from"], sent["to"]) == (address, sender)
        assert (sent["account_sid"], sent["auth_token"]) == (values["account_sid"], token)
        assert sent["status_callback"] == f"{stack.origin(stack.port_b)}{twilio_status_path(address)}"
        refused = await _post_status(stack, fake_twilio, address, sent["sid"], other["auth_token"])
        assert refused.status_code == 401, refused.text
        for sid, status in ((sent["sid"], "delivered"), (uniq("sid"), "failed")):
            taken = await _post_status(stack, fake_twilio, address, sid, token, status=status)
            assert taken.status_code == 204, taken.text


@_ANSWERING
@REPORTS_OF_ONE_MESSAGE
async def test_each_status_of_one_message_counts(
    reports: list[tuple[str, str]],
    media_bridge_stack: tuple[TaiStack, str],
    fake_twilio: FakeTwilio,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    # Twilio reports a message read on WhatsApp alone.
    values = _values(uniq, f"whatsapp:+1650{fresh_digits(7)}")
    route = await answering_route(api, uniq, "twilio", await _pasted(api, values))
    number, token = values["from_number"], values["auth_token"]
    person, text = f"whatsapp:+1650{fresh_digits(7)}", uniq("reported")
    fake_twilio.receipts.withhold(text)
    asked = _message(stack, fake_twilio, to=number, person=person, text=text, auth_token=token)
    assert (await post_inbound(stack, TWILIO_INBOUND_PATH, asked)).status_code == 204
    sid = (await wait_one_send(fake_twilio, text))["sid"]

    async def post(status: str) -> None:
        taken = await _post_status(stack, fake_twilio, number, sid, token, status=status)
        assert taken.status_code == 204, taken.text

    await assert_each_report_counts(api, route, person, sid, reports, post)


@_ANSWERING
@pytest.mark.needs("kind:storage", "setting:MEDIA_INGEST_MAX_IMAGE_BYTES=8192")
async def test_a_numbers_own_limit_refuses_a_picture_the_installations_takes(
    media_bridge_stack: tuple[TaiStack, str], fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values, person = _values(uniq, f"+1650{fresh_digits(7)}"), f"+1650{fresh_digits(7)}"
    connection_id = await _pasted(api, values)
    await answering_route(api, uniq, "twilio", connection_id)

    async def post_picture() -> None:
        ref = uniq("picture")
        fake_twilio.media[ref] = MediaBlob(body=TINY_PNG, content_type="image/png")
        picture = fake_twilio.build_inbound_mms(
            auth_token=values["auth_token"],
            public_url=f"{stack.origin(stack.port_b)}{TWILIO_INBOUND_PATH}",
            twilio_number=values["from_number"],
            human_number=person,
            media_url=fake_twilio.media_url(ref),
            content_type="image/png",
        )
        taken = await post_inbound(stack, TWILIO_INBOUND_PATH, picture)
        assert taken.status_code == 204, taken.text

    def said() -> list[str]:
        return [sent["body"] for sent in fake_twilio.messages if sent["to"] == person]

    await assert_own_image_limit_counts(api, connection_id, post_picture, said)


@_ANSWERING
async def test_a_refused_credential_takes_the_number_out_of_use_until_its_reconnect(
    media_bridge_stack: tuple[TaiStack, str], fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq, f"+1650{fresh_digits(7)}")
    number, person = values["from_number"], f"+1650{fresh_digits(7)}"
    connection_id = await _pasted(api, values)
    await answering_route(api, uniq, "twilio", connection_id)
    fake_twilio.calls.answers["Messages", values["auth_token"]] = _REFUSED_CREDENTIAL

    def message(text: str, auth_token: str) -> SignedInbound:
        return _message(stack, fake_twilio, to=number, person=person, text=text, auth_token=auth_token)

    taken = await post_inbound(stack, TWILIO_INBOUND_PATH, message(uniq("refused"), values["auth_token"]))
    assert taken.status_code == 204, taken.text
    await told_out_of_use(api, connection_id, _REFUSED_TEXT)
    out_of_use = await post_inbound(stack, TWILIO_INBOUND_PATH, message(uniq("while-out"), values["auth_token"]))
    assert out_of_use.status_code == 401, out_of_use.text

    renewed = {**values, "auth_token": uniq("token")}
    await reconnect(api, connection_id, renewed)
    text = uniq("once-back")
    served = await post_inbound(stack, TWILIO_INBOUND_PATH, message(text, renewed["auth_token"]))
    assert served.status_code == 204, served.text
    sent = await wait_one_send(fake_twilio, text)
    assert (sent["from"], sent["auth_token"]) == (number, renewed["auth_token"])


@pytest.mark.backendless
@pytest.mark.needs("setting:notifications-router")
async def test_a_credential_twilio_refuses_is_found_by_the_probe(
    channel_stack: TaiStack, fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    api = channel_stack.api(port=channel_stack.port_a)
    values = _values(uniq, f"+1650{fresh_digits(7)}")
    connection_id = await _pasted(api, values)

    fake_twilio.calls.answers["Account", values["auth_token"]] = _REFUSED_CREDENTIAL

    await told_out_of_use(api, connection_id, _REFUSED_TEXT)


@pytest.mark.parametrize(
    ("interval", "refusal"),
    [
        ("0", "Input should be greater than 0"),
        ("-1", "Input should be greater than 0"),
        ("1.5", "Input should be a valid integer, unable to parse string as an integer"),
    ],
)
async def test_a_probe_interval_that_is_no_positive_integer_is_refused_and_not_stored(
    media_bridge_stack: tuple[TaiStack, str], interval: str, refusal: str
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)

    answer = await api.post("/api/config/env", json={"env": {_PROBE_INTERVAL: interval}}, expect=400)

    assert answer == {"error": f"{_PROBE_INTERVAL}: {refusal}"}
    assert _PROBE_INTERVAL not in (await api.get("/api/config/env"))["env"]


@pytest.mark.backendless
@pytest.mark.needs("setting:monitor-backend", "setting:tool:notify_user", "store:redis")
async def test_a_send_on_no_conversation_keeps_its_number_through_a_refusal_and_is_told_its_receipt(
    channel_stack: TaiStack, fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    values = channel_account_fields("twilio")
    number, token = values["from_number"], values["auth_token"]
    text = uniq("notice")
    fake_twilio.receipts.withhold(text)
    notice = {"message": text, "channel": "twilio"}

    # A refusal that is not of the credential fails the send alone.
    fake_twilio.calls.answers["Messages", token] = _REFUSED_RECIPIENT
    refused = await call_as(stack, None, "notify_user", notice, port=stack.port_a)
    assert "Twilio rejected the send: HTTP 400: code=21610" in refusal_text(refused)
    api = stack.api(port=stack.port_a)
    (standing,) = [held for held in await connections_of(api, _CONNECTOR) if held["account_identity"] == number]
    assert (await connection_view(api, standing["connection_id"]))["state"] == "connected"
    del fake_twilio.calls.answers["Messages", token]

    told = await call_as(stack, None, "notify_user", notice, port=stack.port_a)
    assert not told.is_error, told.content
    (sent,) = fake_twilio.sends_matching(text)
    taken = await _post_status(stack, fake_twilio, number, sent["sid"], token, status="undelivered")
    assert taken.status_code == 204, taken.text

    # The door answers once the receipt is an event under the send's span.
    (event,) = [event for event in decoded_records(stack, "monitor_events") if sent["sid"] in event["input"]]
    assert (event["name"], event["level"]) == ("delivery_receipt", "ERROR")
    assert json.loads(event["input"]) == {"provider_message_id": sent["sid"], "status": "failed", "errors": None}
    assert event["trace_id"], event
    assert event["parent_span_id"], event
