"""Which line a send goes out from: the default connection with no sender, a route's own line into its conversation.

A person's notification and a question go out from the connection the channel's setting names on whichever replica they
start, each reading it once for its address and once for its send, and the question's answer is taken at the door with
no route of the account. A turn's send to the person it answers, a message by hand and a late answer go from the
route's line; a turn's send to anybody else from the default one. A send whose line is refused is refused with it, and
one on a route is listed failed to the route's owner.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.connections import connect_shared, name_default_connection, reconnect
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text
from tai42_e2e_fixtures.account_channel import HELD_RECIPIENT_PREFIX, AccountPost, address_release_key, reads_key
from tai42_e2e_fixtures.line_steps import OUT_OF_USE_TEXT, line_identity
from tai42_e2e_kinds.names import (
    LINE_CHANNEL,
    LINE_CONNECTOR,
    LINE_FIELD,
    LINE_WAY,
    TWO_WAY_CHANNEL,
    TWO_WAY_DEFAULT_CONNECTION_SETTING,
)

from ._account_support import (
    ACCOUNT_DEADLINE,
    Holder,
    connect_line,
    holder,
    put_out_of_use,
    reads_of,
    record_value,
    sends_to,
    slug,
    thread_of,
    transcript_of,
    wait_failed_saying,
    wait_sends_to,
)

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:accounts",
        "kind:channels:e2e-line-channel",
        "kind:channels:e2e-two-way-channel",
        "kind:connectors",
        "kind:interactions",
        "mutable",
        "probe-tools",
        "store:redis",
        "topology:replicas",
        "setting:conversations:redis",
        "setting:manifest:connectors=e2e_line,e2e_two_way_channel",
        "setting:seeded-access-control",
    ),
]

#: A picture a notice carries.
_PICTURE = "https://media.test/picture.png"

#: What a turn that asked nothing answers its sender.
_DONE = "done"


@dataclass(frozen=True)
class _Line:
    """A line connected, and the person who connected it."""

    owner: Holder
    key: str
    account: str
    connection_id: str


async def _line(stack: TaiStack, uniq: Callable[[str], str]) -> _Line:
    person, line_key = await holder(stack, uniq), uniq("line-key")
    made = await connect_line(person.api, line_key)
    return _Line(person, line_key, line_identity(line_key), made["connection_id"])


@pytest.fixture(scope="module")
def default_line(channel_accounts_stack: TaiStack) -> _Line:
    """The line a send with no sender goes out from. A case that names another names this one again."""

    async def named() -> _Line:
        line = await _line(channel_accounts_stack, lambda prefix: f"{prefix}_{uuid4().hex[:8]}")
        await name_default_connection(channel_accounts_stack.api(), LINE_CHANNEL, line.connection_id)
        return line

    return asyncio.run(named())


async def _notified(stack: TaiStack, recipient: str, message: str, **more: Any) -> Any:
    arguments = {"message": message, "channel": LINE_CHANNEL, "recipient": recipient, **more}
    return await call_as(stack, stack.auth_token, "notify_user", arguments, port=stack.port_b)


async def _asked(stack: TaiStack, recipient: str, question: str) -> object:
    """The answer of a question the root key asks ``recipient`` with no sender."""
    arguments = {"question": question, "channel": LINE_CHANNEL, "recipient": recipient}
    return await ask_over(stack.mcp(port=stack.port_a, auth=stack.auth_token), arguments)


def _call(tool: str, **arguments: Any) -> str:
    """The message that has a :func:`_calling_route`'s turn call ``tool`` over the line channel."""
    return json.dumps({"tool_name": tool, "arguments": {"channel": LINE_CHANNEL, **arguments}, "seconds": 0})


async def _calling_route(owner: Holder, name: str, connection_id: str) -> None:
    """Write ``owner``'s route ``name``: its turn makes the call its message states, and answers a question's answer."""
    body = {
        **recording_route_body(
            channel=LINE_CHANNEL,
            target_kind="tool",
            target_name="e2e_run_then_hold",
            runs_as=owner.key_id,
            connection_id=connection_id,
        ),
        "start_expr": {"content": ".message | fromjson"},
        "reply_expr": {"content": f'(.result.answer)? // "{_DONE}"'},
    }
    await owner.api.post(f"/api/conversations/{name}", json=body)


async def _posted(
    stack: TaiStack, uniq: Callable[[str], str], account: str, sender: str, text: str, *, port: int | None = None
) -> str:
    """Where ``sender``'s message ``text`` to ``account`` ended at the door."""
    post = AccountPost(account=account, message_id=uniq("message"), client_address=sender, text=text)
    return (await taken_at_door(stack, port or stack.port_a, LINE_CHANNEL, post)).ended


def _said(sends: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(send["text"], send["connection_id"]) for send in sends]


async def test_a_send_with_no_sender_and_no_default_connection_is_refused_naming_the_setting(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    recipient = uniq("recipient")
    arguments = {"message": "hello", "channel": TWO_WAY_CHANNEL, "recipient": recipient}

    refused = await call_as(stack, stack.auth_token, "notify_user", arguments)
    assert f"a send with no sender needs {TWO_WAY_DEFAULT_CONNECTION_SETTING}" in refusal_text(refused)

    # The sender is the platform's to name, never a caller's.
    named = await call_as(stack, stack.auth_token, "notify_user", {**arguments, "sender_identity": uniq("account")})
    assert "sender_identity is set by the platform" in refusal_text(named)
    assert sends_to(stack, TWO_WAY_CHANNEL, recipient) == []


async def test_a_notification_and_a_question_go_out_from_the_default_connection_and_the_door_takes_the_answer(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack, connection_id, account = channel_accounts_stack, default_line.connection_id, default_line.account
    recipient = uniq("recipient")
    read, posted = len(reads_of(stack, LINE_CHANNEL, connection_id)), len(reads_of(stack, LINE_CHANNEL, account))

    answer_of(await _notified(stack, recipient, "hello"))
    assert reads_of(stack, LINE_CHANNEL, connection_id)[read:] == ["address", "send"]

    question = uniq("question")
    asked = asyncio.create_task(_asked(stack, recipient, question))
    try:
        notified, delivered = await wait_sends_to(stack, LINE_CHANNEL, recipient, count=2)
        assert (notified["act"], notified["text"]) == ("notify", "hello")
        assert (delivered["act"], delivered["text"]) == ("deliver", question)
        for send in (notified, delivered):
            assert (send["our_identity"], send["connection_id"]) == (account, connection_id)
        assert reads_of(stack, LINE_CHANNEL, connection_id)[read:] == ["address", "send"] * 2

        # Another person's message on the account answers nothing: it is their own.
        assert await _posted(stack, uniq, account, uniq("other"), "yes") == "no_route"
        assert await _posted(stack, uniq, account, recipient, "yes, go on", port=stack.port_b) == "answered"
        assert await asyncio.wait_for(asked, ACCOUNT_DEADLINE) == "yes, go on"
    finally:
        await cancel_and_wait(asked)
    assert reads_of(stack, LINE_CHANNEL, account)[posted:] == ["door", "door"]


async def test_a_person_is_asked_one_question_at_a_time_and_the_next_goes_out_once_the_first_is_cancelled(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack = channel_accounts_stack
    recipient = uniq("recipient")
    first, second, third = uniq("first"), uniq("second"), uniq("third")

    waiting = asyncio.create_task(_asked(stack, recipient, first))
    try:
        (sent,) = await wait_sends_to(stack, LINE_CHANNEL, recipient)
        refused = await call_as(
            stack,
            stack.auth_token,
            "ask",
            {"question": second, "channel": LINE_CHANNEL, "recipient": recipient},
            port=stack.port_b,
        )
        assert "a question is already pending in this conversation" in refusal_text(refused)
        await stack.api().post(f"/api/interactions/{sent['interaction_id']}/cancel")
    finally:
        waiting.cancel()
        await asyncio.wait((waiting,))

    asked = asyncio.create_task(_asked(stack, recipient, third))
    try:
        sends = await wait_sends_to(stack, LINE_CHANNEL, recipient, count=2)
        assert [send["text"] for send in sends] == [first, third]
        assert await _posted(stack, uniq, default_line.account, recipient, "yes") == "answered"
        assert await asyncio.wait_for(asked, ACCOUNT_DEADLINE) == "yes"
    finally:
        await cancel_and_wait(asked)


async def test_a_default_line_out_of_use_refuses_a_send_with_the_cause_until_it_is_connected_again(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack = channel_accounts_stack
    recipient = uniq("recipient")
    try:
        await put_out_of_use(stack, uniq, default_line.account)
        refused = refusal_text(await _notified(stack, recipient, "out of use"))
        assert f"your line for {LINE_CHANNEL}: {OUT_OF_USE_TEXT}" in refused
    finally:
        await reconnect(default_line.owner.api, default_line.connection_id, {LINE_FIELD: default_line.key})

    answer_of(await _notified(stack, recipient, "in use"))
    assert _said(sends_to(stack, LINE_CHANNEL, recipient)) == [("in use", default_line.connection_id)]


async def test_a_turn_s_notice_goes_to_its_sender_from_the_route_s_line_and_to_anyone_else_from_the_default_one(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack = channel_accounts_stack
    line = await _line(stack, uniq)
    sender, other, name = uniq("sender"), uniq("other"), slug(uniq, "calling-route")
    await _calling_route(line.owner, name, line.connection_id)

    here = _call("notify_user", message="here", recipient=sender, media=[{"kind": "image", "url": _PICTURE}])
    assert await _posted(stack, uniq, line.account, sender, here) == "accepted"
    sent = await wait_sends_to(stack, LINE_CHANNEL, sender, count=2)
    assert _said(sent) == [("here", line.connection_id), (_DONE, line.connection_id)]
    assert [send["media"] for send in sent] == [[_PICTURE], []]
    # Telling whose the recipient is costs one address read, whoever they are; the send then reads its own line twice.
    into = ["door", "address", "address", "send", "send"]
    assert reads_of(stack, LINE_CHANNEL, line.account) == into

    read = len(reads_of(stack, LINE_CHANNEL, default_line.connection_id))
    there = _call("notify_user", message="there", recipient=other)
    assert await _posted(stack, uniq, line.account, sender, there, port=stack.port_b) == "accepted"
    assert _said(await wait_sends_to(stack, LINE_CHANNEL, other)) == [("there", default_line.connection_id)]
    await wait_sends_to(stack, LINE_CHANNEL, sender, count=3)
    assert reads_of(stack, LINE_CHANNEL, line.account) == [*into, "door", "address", "send"]
    assert reads_of(stack, LINE_CHANNEL, default_line.connection_id)[read:] == ["address", "send"]

    by_hand = {"thread_id": thread_of(name, sender), "text": "by hand"}
    await line.owner.api.post(f"/api/conversations/{name}/thread/messages", json=by_hand)
    sent = await wait_sends_to(stack, LINE_CHANNEL, sender, count=4)
    assert _said(sent)[2:] == [(_DONE, line.connection_id), ("by hand", line.connection_id)]


async def test_a_person_asked_on_two_lines_answers_each_question_on_the_line_it_came_from(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack = channel_accounts_stack
    line = await _line(stack, uniq)
    sender, name = uniq("sender"), slug(uniq, "calling-route")
    in_turn, elsewhere = uniq("in-turn"), uniq("elsewhere")
    await _calling_route(line.owner, name, line.connection_id)

    message = _call("e2e_ask_then_hold", question=in_turn, recipient=sender, seconds=0)
    assert await _posted(stack, uniq, line.account, sender, message) == "accepted"
    await wait_sends_to(stack, LINE_CHANNEL, sender)
    assert reads_of(stack, LINE_CHANNEL, line.account) == ["door", "address", "address", "send"]
    asked = asyncio.create_task(_asked(stack, sender, elsewhere))
    try:
        questions = await wait_sends_to(stack, LINE_CHANNEL, sender, count=2)
        assert _said(questions) == [(in_turn, line.connection_id), (elsewhere, default_line.connection_id)]

        assert await _posted(stack, uniq, default_line.account, sender, "to the default line") == "answered"
        assert await asyncio.wait_for(asked, ACCOUNT_DEADLINE) == "to the default line"
    finally:
        await cancel_and_wait(asked)
    assert await _posted(stack, uniq, line.account, sender, "to the route", port=stack.port_b) == "answered"

    sent = await wait_sends_to(stack, LINE_CHANNEL, sender, count=3)
    assert _said(sent)[2:] == [("to the route", line.connection_id)]
    # The answer was the question's: it began no turn of the route.
    records = await transcript_of(line.owner.api, name, sender)
    assert [record["inbound_text"] for record in records if record["origin"] == "client"] == [message]


async def test_a_refused_answer_is_told_from_the_line_it_came_to_and_the_right_one_ends_the_turn_from_its_route_s(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str], default_line: _Line
) -> None:
    stack = channel_accounts_stack
    line = await _line(stack, uniq)
    sender, other, question, name = uniq("sender"), uniq("other"), uniq("question"), slug(uniq, "parking-route")
    ask = {
        "channel": LINE_CHANNEL,
        "recipient": other,
        "answer_format": "free",
        "schema": {"type": "string", "enum": ["go on"]},
    }
    route = {
        **recording_route_body(
            channel=LINE_CHANNEL,
            target_kind="tool",
            target_name="e2e_tool_target_park",
            runs_as=line.owner.key_id,
            connection_id=line.connection_id,
        ),
        "start_expr": {"content": f"{{marker: .message}} + {json.dumps(ask)}"},
        "reply_expr": {"content": ".result.answer"},
    }
    await line.owner.api.post(f"/api/conversations/{name}", json=route)
    assert await _posted(stack, uniq, line.account, sender, question) == "accepted"
    (asked,) = await wait_sends_to(stack, LINE_CHANNEL, other)
    assert (asked["act"], asked["connection_id"]) == ("deliver", default_line.connection_id)

    unknown = str(uuid4())
    try:
        await name_default_connection(stack.api(), LINE_CHANNEL, unknown)
        refused = refusal_text(await _notified(stack, uniq("recipient"), "hello"))
        assert f"no connection of {LINE_CONNECTOR} stands for {unknown}" in refused
        assert await _posted(stack, uniq, default_line.account, other, "not that") == "answer_refused"
    finally:
        await name_default_connection(stack.api(), LINE_CHANNEL, default_line.connection_id)
    _, notice = await wait_sends_to(stack, LINE_CHANNEL, other, count=2)
    assert notice["text"].startswith("Sorry, that didn't match what the question expects.")
    assert notice["connection_id"] == default_line.connection_id

    assert await _posted(stack, uniq, default_line.account, other, "go on") == "answered"
    assert _said(await wait_sends_to(stack, LINE_CHANNEL, sender)) == [("go on", line.connection_id)]


async def test_a_notice_a_question_and_a_message_by_hand_on_a_route_whose_line_was_unshared_are_listed_failed(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, person = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    line_key, sender, name = uniq("line-key"), uniq("sender"), slug(uniq, "calling-route")
    account, notice, question = line_identity(line_key), uniq("notice"), uniq("question")
    connection_id = await connect_shared(admin.api, LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: line_key})
    try:
        await _calling_route(person, name, connection_id)
        await admin.api.post(f"/api/connections/{connection_id}/unshare")

        for call in (
            _call("notify_user", message=notice, recipient=sender),
            _call("e2e_ask_then_hold", question=question, recipient=sender, seconds=0),
        ):
            assert await _posted(stack, uniq, account, sender, call) == "accepted"
        by_hand = {"thread_id": thread_of(name, sender), "text": "by hand"}
        await person.api.post(f"/api/conversations/{name}/thread/messages", json=by_hand)

        for words, sent_by in ((notice, "notify"), (question, "ask"), ("by hand", None)):
            record = await wait_failed_saying(person, name, words)
            assert record["sent_by"] == sent_by
            # A message by hand is a delivery, whose record holds no reason.
            assert sent_by is None or f"connection {connection_id} is not yours" in record["error"]
        assert sends_to(stack, LINE_CHANNEL, sender) == []
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")


async def test_a_notice_begun_before_its_route_moved_to_another_line_is_refused_naming_both(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    line = await _line(stack, uniq)
    second = await connect_line(line.owner.api, uniq("line-key"))
    sender, notice, name = f"{HELD_RECIPIENT_PREFIX}{uniq('sender')}", uniq("notice"), slug(uniq, "calling-route")
    await _calling_route(line.owner, name, line.connection_id)

    call = _call("notify_user", message=notice, recipient=sender)
    assert await _posted(stack, uniq, line.account, sender, call) == "accepted"
    # The door's read, then the address read the turn's notice is held at.
    await wait_decoded_records(stack, reads_key(LINE_CONNECTOR, line.account), count=2, deadline=ACCOUNT_DEADLINE)
    await _calling_route(line.owner, name, second["connection_id"])
    await record_value(stack, address_release_key(LINE_CONNECTOR, sender), "released")

    record = await wait_failed_saying(line.owner, name, notice)
    assert record["sent_by"] == "notify"
    refusal = f"route {name} answers for {second['account_identity']} now; the send was begun as {line.account}"
    assert refusal in record["error"]
    assert notice not in [send["text"] for send in sends_to(stack, LINE_CHANNEL, sender)]
