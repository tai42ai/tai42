"""The working-on-it indicator while a run's questions to its user stand, end to end.

One run asks its user two questions at once (``e2e_sibling_asks_park``) and finishes only when
both are answered (``e2e_sibling_asks_resume``). While a question stands the user is the one who
owes an answer, so no indicator shows; once the last one is answered the run owes the user its
reply, so the indicator shows until that reply goes out:

* web, answered one at a time: no active ``chat.working`` frame follows the first answer; active
  frames follow the second, up to the reply;
* web, two questions to the caller that one message answers (the route's ``resume_expr`` resumes
  both from ``$parked``): active frames arrive while the run works, up to the reply;
* the ``stub_working`` counting channel, answered one at a time: no indicator call follows the
  first answer; indicator calls follow the second;
* the ``stub_working`` counting channel, one question the turn waits on, answered over the medium:
  the first indicator call after the answer names the answer's own message.

The web legs read the frames the way the page does, off the chat stream; the stub leg reads the
calls the stub channel recorded.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import cast

import pytest
import redis as redis_lib

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_absent_async, wait_for_async
from tai42_e2e.webchat import WebChatClient
from tai42_e2e_fixtures.stub_addressing import STUB_DEFAULT_IDENTITY

pytestmark = pytest.mark.needs(
    "kind:identity",
    "probe-tools",
    "store:redis",
    "setting:conversations:redis",
    "setting:seeded-access-control",
    "setting:tai42_e2e_fixtures.stub_channel",
)

_WORKING = "chat.working"

# A position in the web working stream: an entry id as ``(milliseconds, sequence)``.
_Position = tuple[int, int]

# How long the fire that completes the run holds it open before its reply: past the web channel's
# refresh interval, so at least one refresh lands after the probe shows the run resumed.
_HOLD_SECONDS = 7.0

# How long a leg watches for an indicator after the first answer: past the immediate assert an
# opened stretch sends, and past one stub refresh interval.
_QUIET_SECONDS = 3.0

# The web route's door contract when one message answers every standing caller question: a
# message resumes each with its text, and starts the run only when none stands.
_RESUME_ALL_EXPR = (
    '.message as $text | [$parked[] | select(.status == "asking" and .to == "caller") | {id: .id, payload: $text}]'
)
_START_UNLESS_PARKED = "if ($parked | length) > 0 then null else {start} end"


def _park_start_expr(marker: str, channel: str, *, recipient_prefix: str = "") -> str:
    recipient = f'("{recipient_prefix}" + .sender)' if recipient_prefix else ".sender"
    return f'{{marker: "{marker}", channel: "{channel}", recipient: {recipient}, hold_seconds: {_HOLD_SECONDS}}}'


def _ask_then_hold_start_expr(question: str, channel: str) -> str:
    return f'{{question: "{question}", channel: "{channel}", recipient: .sender, seconds: {_HOLD_SECONDS}}}'


def _caller_park_start_expr(marker: str) -> str:
    start = f'{{marker: "{marker}", to: "caller", hold_seconds: {_HOLD_SECONDS}}}'
    return _START_UNLESS_PARKED.format(start=start)


async def _create_route(
    stack: TaiStack,
    uniq: Callable[[str], str],
    *,
    channel: str,
    our_identity: str,
    start_expr: str,
    resume_expr: str | None = None,
    target_name: str = "e2e_sibling_asks_park",
) -> str:
    execution_key = uniq("wsq-exec")
    await stack.api(stack.port_b).post(
        "/api/auth/api-keys",
        json={"user_id": execution_key, "description": "e2e working-signal questions key", "scopes": ["e2e-all"]},
    )
    body: dict[str, object] = {
        "door": "channel",
        "target_kind": "tool",
        "target_name": target_name,
        "execution_key": execution_key,
        "channel": channel,
        "our_identity": our_identity,
        "start_expr": {"content": start_expr},
        "reply_expr": {"content": ".result.answer"},
    }
    if resume_expr is not None:
        body["resume_expr"] = {"content": resume_expr}
    route_name = uniq("wsq-route").replace("_", "-")
    await stack.api(stack.port_b).post(f"/api/conversations/{route_name}", json=body)
    return route_name


@pytest.fixture
async def routes_deleted_after(working_signal_stack: tuple[TaiStack, str]) -> AsyncIterator[list[str]]:
    """Names of the routes a test created, deleted when it ends: the stub legs all route the stub's
    default identity, which one route holds at a time."""
    stack, _ = working_signal_stack
    route_names: list[str] = []
    yield route_names
    for route_name in route_names:
        await stack.api(stack.port_b).delete(f"/api/conversations/{route_name}")


async def _wait_records(stack: TaiStack, key: str, count: int, *, deadline: float = 30.0) -> list[dict]:
    async def probe() -> list[dict] | None:
        records = [json.loads(raw) for raw in stack.records(key)]
        return records if len(records) >= count else None

    return await wait_for_async(probe, deadline=deadline, message=f"fewer than {count} probe records under {key!r}")


async def _parked_questions(stack: TaiStack, marker: str) -> tuple[str, str]:
    (park,) = await _wait_records(stack, f"sibling_asks_park:{marker}", 1)
    first, second = park["interaction_ids"]
    return first, second


def _active(frames: list[dict]) -> list[dict]:
    return [data for data in frames if data["active"]]


def _reply_out(text: str) -> Callable[[str, dict], bool]:
    return lambda event, data: event == "chat.message" and data["direction"] == "out" and data["text"] == text


class _StreamTail:
    """Every frame the visitor's chat stream sends, collected live until the run's reply arrives.

    The stream is read through ``WebChatClient.frames``, whose predicate sees every frame: the
    predicate records each one and accepts the reply, so ``frames`` holds what arrived so far and
    the task ends at the reply."""

    def __init__(self, web: WebChatClient, reply: str) -> None:
        self.frames: list[tuple[str, dict]] = []
        self._is_reply = _reply_out(reply)
        self._task = asyncio.create_task(web.frames(until=self._take, deadline=90.0))

    def _take(self, event: str, data: dict) -> bool:
        self.frames.append((event, data))
        return self._is_reply(event, data)

    def working_after(self, position: _Position) -> list[dict]:
        """The working frames written after ``position`` in the working stream, in the order written."""
        return [data for event, data in self.frames if event == _WORKING and _position(data["id"]) > position]

    async def until_reply(self) -> None:
        await asyncio.wait_for(asyncio.shield(self._task), timeout=90.0)

    async def close(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, AssertionError):
            await self._task


@contextlib.asynccontextmanager
async def _tail(web: WebChatClient, reply: str) -> AsyncIterator[_StreamTail]:
    tail = _StreamTail(web, reply)
    try:
        yield tail
    finally:
        await tail.close()


def _position(entry_id: str) -> _Position:
    milliseconds, sequence = entry_id.split("-")
    return int(milliseconds), int(sequence)


def _working_position(stack: TaiStack, web: WebChatClient) -> _Position:
    """The id of the newest frame in the visitor's working stream, ``(0, 0)`` while it holds none.

    The stream keeps only its newest frame and every id it hands out is above the last one, so a
    frame written after this call sits after this position."""
    client = redis_lib.Redis.from_url(stack.resources.redis_url, decode_responses=True)
    try:
        newest = cast("list[tuple[str, dict[str, str]]]", client.xrevrange(web.working_key, count=1))
    finally:
        client.close()
    return _position(newest[0][0]) if newest else (0, 0)


def _past_the_turns_in_flight_assert(frames: list[dict]) -> list[dict]:
    """The frames written after the park, less the one assert the turn's own loop may have had in flight.

    Once both questions stand the turn's loop asserts nothing more past that one, which its pause (or
    its stop at the turn's end) follows with the clear."""
    return frames[1:] if frames and frames[0]["active"] else frames


def _assert_the_turns_in_flight_assert_was_cleared(frames: list[dict]) -> None:
    if frames and frames[0]["active"]:
        assert len(frames) > 1, f"the turn's in-flight assert was not followed by its clear: {frames!r}"
        assert not frames[1]["active"], f"the turn's in-flight assert was not followed by its clear: {frames!r}"


async def _open_web_visitor(
    stack: TaiStack, uniq: Callable[[str], str], marker: str, *, to_caller: bool = False
) -> WebChatClient:
    identity = uniq("wsq-site").replace("_", "-")
    if to_caller:
        start_expr, resume_expr = _caller_park_start_expr(marker), _RESUME_ALL_EXPR
    else:
        start_expr, resume_expr = _park_start_expr(marker, "web", recipient_prefix=f"{identity}:"), None
    await _create_route(
        stack, uniq, channel="web", our_identity=identity, start_expr=start_expr, resume_expr=resume_expr
    )
    web, page = await WebChatClient.open_page(stack.origin(stack.port_b), identity, store_url=stack.resources.redis_url)
    assert page.status_code == 200, page.text
    return web


@pytest.mark.needs("kind:channels:web")
async def test_web_shows_no_working_frame_while_a_sibling_question_stands_then_shows_it_until_the_reply(
    working_signal_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root_token = working_signal_stack
    marker = uniq("wsq-web")
    web = await _open_web_visitor(stack, uniq, marker)

    sent = await web.send(uniq("wsq-web-msg"))
    assert sent.status_code == 200, sent.text
    first, second = await _parked_questions(stack, marker)
    parked = _working_position(stack, web)

    async with _tail(web, "one+two") as tail:
        answered = await web.answer(first, "one")
        assert answered.status_code == 200, answered.text
        (resumed,) = await _wait_records(stack, f"sibling_asks_resume:{marker}", 1)
        assert resumed["buffered"] is True

        async def shown_while_a_question_stands() -> list[dict] | None:
            return _active(_past_the_turns_in_flight_assert(tail.working_after(parked))) or None

        await wait_absent_async(
            shown_while_a_question_stands,
            window=_QUIET_SECONDS,
            message="a working frame showed while a question to the user stood",
        )
        _assert_the_turns_in_flight_assert_was_cleared(tail.working_after(parked))

        before_second_answer = _working_position(stack, web)
        answered = await web.answer(second, "two")
        assert answered.status_code == 200, answered.text
        resumed_both = await _wait_records(stack, f"sibling_asks_resume:{marker}", 2)
        assert [record["buffered"] for record in resumed_both] == [True, False]
        await tail.until_reply()

    assert _active(tail.working_after(before_second_answer)), (
        f"no working frame while the run owed its reply: {tail.frames!r}"
    )


@pytest.mark.needs("kind:channels:web")
async def test_web_shows_working_frames_while_one_message_answering_both_caller_questions_is_worked_on(
    working_signal_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root_token = working_signal_stack
    marker = uniq("wsq-webone")
    web = await _open_web_visitor(stack, uniq, marker, to_caller=True)

    sent = await web.send(uniq("wsq-webone-msg"))
    assert sent.status_code == 200, sent.text
    await _parked_questions(stack, marker)
    parked = _working_position(stack, web)

    answer = uniq("wsq-webone-ans")
    async with _tail(web, f"{answer}+{answer}") as tail:
        answered = await web.send(answer)
        assert answered.status_code == 200, answered.text
        resumed = await _wait_records(stack, f"sibling_asks_resume:{marker}", 2)
        assert [record["buffered"] for record in resumed] == [True, False]
        await tail.until_reply()

    assert _active(_past_the_turns_in_flight_assert(tail.working_after(parked))), (
        f"no working frame while the run worked on the answers: {tail.frames!r}"
    )


def _indicator_calls(stack: TaiStack, recipient: str) -> list[dict]:
    """Every indicator call the counting stub recorded for ``recipient``, in the order the loop made them.

    One loop makes its calls one after another and the stub appends each as it is made, so the list
    is the loop's own order."""
    return [json.loads(raw) for raw in stack.records(f"working_signal:{recipient}")]


def _active_after(calls: list[dict], start: int) -> list[dict]:
    return [call for call in calls[start:] if call["active"]]


async def test_stub_indicator_is_not_called_while_a_sibling_question_stands_then_is_called_until_the_reply(
    working_signal_stack: tuple[TaiStack, str], uniq: Callable[[str], str], routes_deleted_after: list[str]
) -> None:
    stack, root_token = working_signal_stack
    marker = uniq("wsq-stub")
    user = uniq("wsquser").replace("_", "-")
    inbound_id = uniq("wsqpmid").replace("_", "-")
    medium_id = uniq("wsqmid").replace("_", "-")
    # The ask names no sender identity, so the stub sends it from its default identity; the route
    # carries the same identity, so the questions go to the very user the run owes its reply.
    route_name = await _create_route(
        stack,
        uniq,
        channel="stub_working",
        our_identity=STUB_DEFAULT_IDENTITY,
        start_expr=_park_start_expr(marker, "stub_working"),
    )
    routes_deleted_after.append(route_name)
    async with stack.mcp(port=stack.port_a, auth=root_token) as mcp:
        accepted = await mcp.call_tool(
            "e2e_channel_inbound",
            {
                "channel": "stub_working",
                "our_identity": STUB_DEFAULT_IDENTITY,
                "client_address": user,
                "provider_message_id": inbound_id,
                "medium_message_id": medium_id,
                "text": uniq("wsq-stub-msg"),
            },
        )
    assert not accepted.is_error, accepted
    first, second = await _parked_questions(stack, marker)
    # Both questions stand from here on, so the turn's own loop asserts nothing more past the one assert
    # it may have in flight, which its pause (or its stop at the turn's end) follows with the clear.
    parked = len(_indicator_calls(stack, user))

    answered = await stack.api(stack.port_a).post(f"/api/interactions/{first}/answer", json={"answer": "one"})
    assert answered["status"] == "answered"
    (resumed,) = await _wait_records(stack, f"sibling_asks_resume:{marker}", 1)
    assert resumed["buffered"] is True

    async def called_while_a_question_stands() -> list[dict] | None:
        # The first call after the park may be the turn's in-flight assert; any later one is not.
        return _active_after(_indicator_calls(stack, user), parked + 1) or None

    await wait_absent_async(
        called_while_a_question_stands,
        window=_QUIET_SECONDS,
        message="the indicator was called while a question to the user stood",
    )
    after_park = _indicator_calls(stack, user)[parked:]
    if after_park and after_park[0]["active"]:
        assert len(after_park) > 1, f"the turn's in-flight assert was not followed by its clear: {after_park!r}"
        assert not after_park[1]["active"], f"the turn's in-flight assert was not followed by its clear: {after_park!r}"

    before_second_answer = len(_indicator_calls(stack, user))
    answered = await stack.api(stack.port_a).post(f"/api/interactions/{second}/answer", json={"answer": "two"})
    assert answered["status"] == "answered"
    resumed_both = await _wait_records(stack, f"sibling_asks_resume:{marker}", 2)
    assert [record["buffered"] for record in resumed_both] == [True, False]

    async def called_while_the_reply_is_owed() -> list[dict] | None:
        return _active_after(_indicator_calls(stack, user), before_second_answer) or None

    calls = await wait_for_async(
        called_while_the_reply_is_owed,
        deadline=_HOLD_SECONDS,
        message="the indicator was never called while the run owed its reply",
    )
    # Answers given off the medium carry no message: the indicator names the user's newest one.
    assert {call["medium_message_id"] for call in calls} == {medium_id}, calls


async def test_stub_indicator_after_a_question_answered_over_the_medium_names_the_answers_message(
    working_signal_stack: tuple[TaiStack, str], uniq: Callable[[str], str], routes_deleted_after: list[str]
) -> None:
    stack, root_token = working_signal_stack
    user = uniq("wsquser").replace("_", "-")
    medium_id = uniq("wsqmid").replace("_", "-")
    answer_medium_id = uniq("wsqamid").replace("_", "-")
    route_name = await _create_route(
        stack,
        uniq,
        channel="stub_working",
        our_identity=STUB_DEFAULT_IDENTITY,
        start_expr=_ask_then_hold_start_expr(uniq("wsq-question"), "stub_working"),
        target_name="e2e_ask_then_hold",
    )
    routes_deleted_after.append(route_name)
    async with stack.mcp(port=stack.port_a, auth=root_token) as mcp:
        accepted = await mcp.call_tool(
            "e2e_channel_inbound",
            {
                "channel": "stub_working",
                "our_identity": STUB_DEFAULT_IDENTITY,
                "client_address": user,
                "provider_message_id": uniq("wsqpmid").replace("_", "-"),
                "medium_message_id": medium_id,
                "text": uniq("wsq-stub-msg"),
            },
        )
    assert not accepted.is_error, accepted
    (asked,) = await _wait_records(stack, f"stub_asked:{user}", 1)
    # The turn waits on its question from here on, so it asserts nothing more past the one assert it
    # may have in flight, which its pause follows with the clear.
    asking = len(_indicator_calls(stack, user))

    async def called_while_the_question_stands() -> list[dict] | None:
        return _active_after(_indicator_calls(stack, user), asking + 1) or None

    await wait_absent_async(
        called_while_the_question_stands,
        window=_QUIET_SECONDS,
        message="the indicator was called while the question to the user stood",
    )

    before_answer = len(_indicator_calls(stack, user))
    async with stack.mcp(port=stack.port_a, auth=root_token) as mcp:
        answered = await mcp.call_tool(
            "e2e_channel_inbound_answer",
            {
                "channel": "stub_working",
                "our_identity": STUB_DEFAULT_IDENTITY,
                "client_address": user,
                "provider_message_id": uniq("wsqapmid").replace("_", "-"),
                "interaction_id": asked["interaction_id"],
                "medium_message_id": answer_medium_id,
                "text": "yes",
            },
        )
    assert not answered.is_error, answered
    assert answered.data["outcome"] == "forwarded", answered.data

    async def called_while_the_reply_is_owed() -> list[dict] | None:
        return _active_after(_indicator_calls(stack, user), before_answer) or None

    calls = await wait_for_async(
        called_while_the_reply_is_owed,
        deadline=_HOLD_SECONDS,
        message="the indicator was never called while the turn worked on the answer",
    )
    # The stub appends each call as the loop makes it, so the first is the one the answer opened.
    assert calls[0]["medium_message_id"] == answer_medium_id, calls
