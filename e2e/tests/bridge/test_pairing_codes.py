"""A pairing code in its own conversation, and in the records of a conversation.

A code sent back in the conversation it was minted for is refused with a reply of its own, is no guess
and stays open for the other conversation. On a target with multichannel on, every record that holds a
code keeps it masked while the recipient is sent it whole: the ``/link`` reply, a message carrying a
code, a session's reply, an operator's message, a notification, a reply to a question. What is read
from a record, the failed listing, a quote and the lines handed to a target, is masked too. On an api
route the caller the record's address names reads the code whole at the one-message read alone. With
multichannel off a code is plain text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import urlencode

import pytest
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import TWILIO_INBOUND_PATH, post_inbound
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM, BRIDGE_WHATSAPP_PHONE_ID
from tai42_e2e.principals import create_principal
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import (
    INVALID_CODE_TEXT,
    LINK_REPLY_PREFIX,
    LINKED_TEXT,
    BridgeHarness,
    create_web_tool_route,
    extract_pair_code,
    open_visitor,
    post_twilio_status,
    post_twilio_text,
    post_whatsapp_text,
    transcript_path,
    wait_failed_records,
    wait_probe_entries,
    wait_send_to,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:channels:whatsapp",
        "kind:identity",
        "probe-tools",
        "mutable",
        "helper:twilio",
        "helper:whatsapp",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.leg("mock", "twilio", "whatsapp"),
]

_OWN_CODE_TEXT = "This code was sent to you here. Send it from your other conversation to link the two."
# Every api turn here finishes inside its sync wait, so the callback is never dialled.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"
# Past the invalid codes one sender may send before its next ones are refused unread.
_OWN_CODE_SENDS = 8


def _some_code() -> str:
    return f"LINK-{secrets.token_hex(4).upper()}"


@contextlib.asynccontextmanager
async def _tool_route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    channel: str,
    our_identity: str,
    *,
    multichannel: bool = True,
    tool: str = ECHO_TOOL,
    start_expr: str = ECHO_START,
    **fields: Any,
) -> AsyncIterator[str]:
    """A route of ``our_identity`` onto ``tool``, its target's multichannel set, deleted on exit."""
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=multichannel)
    route_name = uniq(f"code-{channel}").replace("_", "-")
    runs_as = uniq(f"code-exec-{channel}")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=tool,
        runs_as=runs_as,
        channel=channel,
        our_identity=our_identity,
        start_expr=start_expr,
        **fields,
    )
    try:
        yield route_name
    finally:
        await bridge.api().delete(f"/api/conversations/{route_name}")


async def test_a_code_sent_back_where_it_was_minted_is_refused_and_still_links_the_other_chat(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    port = bridge.stack.port_b
    number, client = f"+1555{fresh_digits(7)}", f"+1555{fresh_digits(7)}"
    wa_id = fresh_digits(13)
    async with (
        _tool_route(bridge, uniq, "twilio", number) as route_name,
        _tool_route(bridge, uniq, "whatsapp", BRIDGE_WHATSAPP_PHONE_ID),
    ):
        await post_twilio_text(bridge, "/link", our_identity=number, client=client, port=port)
        (link_reply,) = await wait_send_to(bridge.fake_twilio, to=client, needle=LINK_REPLY_PREFIX)
        code = extract_pair_code(link_reply["body"])

        await post_twilio_text(bridge, code, our_identity=number, client=client, port=port)
        await wait_send_to(bridge.fake_twilio, to=client, needle=_OWN_CODE_TEXT)

        # The thread's records hold the code masked, in what was sent and in what came in, and no search finds it.
        items = (await bridge.api().get(transcript_path(route_name, f"bridge:{route_name}:{client}", order="asc")))[
            "items"
        ]
        assert [(item["inbound_text"], item["answer"]) for item in items] == [
            ("/link", link_reply["body"].replace(code, PAIR_CODE_MASK)),
            (PAIR_CODE_MASK, _OWN_CODE_TEXT),
        ]
        assert code not in json.dumps(items)
        search = f"/api/conversations/{route_name}/messages/search?{urlencode({'q': code})}"
        assert (await bridge.api().get(search))["items"] == []

        await post_whatsapp_text(bridge, code, phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, port=port)
        (linked,) = await wait_send_to(bridge.fake_whatsapp, to=wa_id)
        assert linked["body"] == LINKED_TEXT


async def test_a_persons_own_code_is_no_guess_and_is_answered_in_the_routes_words(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    port = bridge.stack.port_b
    number, client, other = (f"+1555{fresh_digits(7)}" for _ in range(3))
    own_words = "You already have this one."
    async with _tool_route(
        bridge,
        uniq,
        "twilio",
        number,
        reply_texts={"pairing_code_own_conversation": {"en": own_words}},
        locale="en",
        turns_per_hour=_OWN_CODE_SENDS + 2,
    ):
        codes: list[str] = []
        for person in (client, other):
            await post_twilio_text(bridge, "/link", our_identity=number, client=person, port=port)
            (link_reply,) = await wait_send_to(bridge.fake_twilio, to=person, needle=LINK_REPLY_PREFIX)
            codes.append(extract_pair_code(link_reply["body"]))
        own, others = codes

        for _ in range(_OWN_CODE_SENDS):
            await post_twilio_text(bridge, own, our_identity=number, client=client, port=port)
        await post_twilio_text(bridge, others, our_identity=number, client=client, port=port)
        await wait_send_to(bridge.fake_twilio, to=client, needle=LINKED_TEXT)
        await wait_send_to(bridge.fake_twilio, to=client, needle=own_words, count=_OWN_CODE_SENDS)
        assert not [send for send in bridge.fake_twilio.sends_matching(INVALID_CODE_TEXT) if send["to"] == client]


async def test_a_code_is_plain_text_on_a_target_with_multichannel_off(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    number, client = f"+1555{fresh_digits(7)}", f"+1555{fresh_digits(7)}"
    text = _some_code()
    async with _tool_route(bridge, uniq, "twilio", number, multichannel=False) as route_name:
        await post_twilio_text(bridge, text, our_identity=number, client=client, port=bridge.stack.port_b)
        (reply,) = await wait_send_to(bridge.fake_twilio, to=client)
        assert reply["body"] == text

        (item,) = (await bridge.api().get(transcript_path(route_name, f"bridge:{route_name}:{client}")))["items"]
        assert (item["inbound_text"], item["answer"]) == (text, text)


async def test_the_api_caller_reads_its_code_whole_and_the_route_owner_masked(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    await bridge.set_target_config(target_kind="tool", target_name=ECHO_TOOL, multichannel=True)
    route_name = uniq("code-api").replace("_", "-")
    runs_as = uniq("code-api-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_api_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        callback_url=_UNREACHABLE_CALLBACK,
        start_expr=ECHO_START,
    )
    principal = uniq("code-api-caller")
    await create_principal(bridge.api(), uniq, kind="service", role="admin", user_id=principal)
    _key, token = await mint_key_for(bridge.api(), uniq, principal, scopes=["e2e-all"])

    sent = await bridge.api(token=token).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("code-api-user"), "text": "/link", "wait_seconds": 20},
        expect=200,
    )
    whole = sent["answer"]["answer"]
    masked = whole.replace(extract_pair_code(whole), PAIR_CODE_MASK)

    assert (await bridge.get_record(route_name, sent["message_id"], token=token))["answer"] == whole
    assert (await bridge.get_record(route_name, sent["message_id"]))["answer"] == masked
    # Its transcript is no delivery: the caller reads the code masked there.
    (item,) = (await bridge.api(token=token).get(transcript_path(route_name, sent["thread_id"])))["items"]
    assert item["answer"] == masked


@pytest.mark.needs("setting:tool:ask", "topology:replicas")
@pytest.mark.usefixtures("bridge_default_accounts")
async def test_a_reply_to_a_question_is_handed_whole_to_the_asker_and_stored_masked(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    question = uniq("code-question")
    reply = _some_code()
    async with _tool_route(bridge, uniq, "twilio", BRIDGE_TWILIO_FROM) as route_name:
        task = asyncio.create_task(
            ask_over(
                bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token),
                {"question": question, "channel": "twilio"},
            )
        )
        try:
            await wait_one_send(bridge.fake_twilio, question)
            await post_twilio_text(
                bridge, reply, our_identity=BRIDGE_TWILIO_FROM, client=BRIDGE_TWILIO_CLIENT, port=bridge.stack.port_b
            )
            assert await asyncio.wait_for(task, timeout=15.0) == reply
        finally:
            await cancel_and_wait(task)

        thread_id = f"bridge:{route_name}:{BRIDGE_TWILIO_CLIENT}"
        (item,) = (await bridge.api().get(transcript_path(route_name, thread_id)))["items"]
        assert item["ask_reply"]["answer"] == PAIR_CODE_MASK
        assert reply not in json.dumps(item)


@pytest.mark.needs("kind:channels:web", "setting:tool:ask", "topology:replicas")
async def test_a_code_in_a_forms_answer_is_handed_whole_to_the_asker_and_stored_masked(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    await bridge.set_target_config(target_kind="tool", target_name=ECHO_TOOL, multichannel=True)
    route_name, identity = await create_web_tool_route(bridge, uniq, "code-form", tool=ECHO_TOOL, start_expr=ECHO_START)
    web = await open_visitor(bridge, identity)
    question, filled = uniq("code-form-question"), {"label": _some_code()}
    task = asyncio.create_task(
        ask_over(
            bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token),
            {
                "question": question,
                "channel": "web",
                "recipient": web.recipient,
                "answer_format": "form",
                "schema": {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
            },
        )
    )
    try:
        frames = await web.frames(until=lambda event, _data: event == "chat.question", deadline=30.0)
        (asked,) = [data for event, data in frames if event == "chat.question"]
        accepted = await web.answer(asked["interaction_id"], filled)
        assert accepted.status_code == 200, accepted.text
        assert await asyncio.wait_for(task, timeout=20.0) == filled
    finally:
        await cancel_and_wait(task)

    (item,) = (await bridge.api().get(transcript_path(route_name, f"bridge:{route_name}:{web.visitor_id}")))["items"]
    assert item["ask_reply"]["answer"] == {"label": PAIR_CODE_MASK}


@pytest.mark.needs("setting:agent-kind:e2e-fake-kind", "setting:tool:notify_user")
@pytest.mark.usefixtures("bridge_default_accounts")
async def test_a_code_a_session_an_operator_or_a_notification_sends_is_stored_masked(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    said, typed, notified = _some_code(), _some_code(), _some_code()
    client = BRIDGE_TWILIO_CLIENT
    runs_as = uniq("code-session-exec")
    agent = await bridge.session_target(runs_as, kind_settings={"reply_prefix": f"{said} "})
    await bridge.set_target_config(target_kind="agent", target_name=agent, multichannel=True)
    route_name = uniq("code-session").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name, agent=agent, runs_as=runs_as, channel="twilio", our_identity=BRIDGE_TWILIO_FROM
    )
    thread_id = f"bridge:{route_name}:{client}"
    try:
        await post_twilio_text(
            bridge, "hello", our_identity=BRIDGE_TWILIO_FROM, client=client, port=bridge.stack.port_b
        )
        await wait_send_to(bridge.fake_twilio, to=client, needle=f"{said} hello")
        await bridge.api().post(
            f"/api/conversations/{route_name}/thread/messages", json={"thread_id": thread_id, "text": typed}
        )
        await wait_send_to(bridge.fake_twilio, to=client, needle=typed)
        await bridge.api().post(
            "/api/notifications", json={"message": notified, "channel": "twilio", "recipient": client}
        )
        await wait_send_to(bridge.fake_twilio, to=client, needle=notified)

        items = (await bridge.api().get(transcript_path(route_name, thread_id, order="asc")))["items"]
    finally:
        await bridge.api().delete(f"/api/conversations/{route_name}")
    answers = [item["answer"] for item in items if item["answer"]]
    assert answers == [f"{PAIR_CODE_MASK} hello", PAIR_CODE_MASK, PAIR_CODE_MASK]
    stored = json.dumps(items)
    assert not [code for code in (said, typed, notified) if code in stored]


@pytest.mark.needs("store:redis")
async def test_a_code_reaches_a_target_a_quote_and_the_failed_listing_masked(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    number, client, key = f"+1555{fresh_digits(7)}", f"+1555{fresh_digits(7)}", uniq("code-read")
    read = "{reply_to, lines: .turn.lines, entries: .turn.unseen.entries}"
    start = f'{{key: {json.dumps(key)}, value: ({read} | tojson), reply: "noted"}}'
    async with _tool_route(bridge, uniq, "twilio", number, tool="e2e_record_and_reply", start_expr=start) as route_name:
        # The test posts this reply's status itself.
        bridge.fake_twilio.receipts.withhold(LINK_REPLY_PREFIX)
        await post_twilio_text(bridge, "/link", our_identity=number, client=client, port=bridge.stack.port_b)
        (sent,) = await wait_send_to(bridge.fake_twilio, to=client, needle=LINK_REPLY_PREFIX)
        code = extract_pair_code(sent["body"])
        masked = sent["body"].replace(code, PAIR_CODE_MASK)

        quoting = bridge.twilio_inbound(
            our_identity=number,
            client=client,
            text="what is this",
            port=bridge.stack.port_b,
            original_replied_sid=sent["sid"],
        )
        assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, quoting)).status_code == 204
        (entry,) = await wait_probe_entries(bridge, key, 1)
        handed = json.loads(entry["value"])
        assert handed["reply_to"] == {"message_id": sent["sid"], "status": "found", "text": masked}
        assert [(line["role"], line["content"]) for line in handed["lines"]] == [
            ("user", "/link"),
            ("assistant", masked),
        ]
        assert [exchange["outcome"]["answer"] for exchange in handed["entries"]] == [masked]
        assert code not in entry["value"]

        await post_twilio_status(bridge, sent, "failed")
        (failed,) = await wait_failed_records(bridge, route_name)
        assert failed["answer"] == masked
        assert code not in json.dumps(failed)
