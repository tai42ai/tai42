"""A conversation route's turn whose model call paused, and the messages that come while it waits.

Over ``model_call_stack``: through the recording channel, the end of a paused turn is delivered to its address; on a
poll-only api route, a message while a question to a person is open withdraws the question and is answered; with a
``start_expr`` that yields null while ``$parked`` holds one, the message starts no turn and is handed at the next one;
and a turn stopped by a newer message while its call waits on a resuming run hands its message and its lines to the
next turn.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.channel_recordings import channel_acts, post_channel_message, recording_route, wait_channel_acts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.pending_asks import left_the_inbox, pending_ids
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_route_targets import operator_sends
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

from ._model_call_pause_support import ASK, HOLD, answer, asking, held, holding, pending_with, row_with
from ._model_call_support import (
    MODEL_CALL_TOOL,
    message_text,
    model_call_rows,
    registered_preset,
    seen_runs,
    sent_messages,
    slug,
    tool_messages,
)

pytestmark = pytest.mark.needs(
    "helper:llm", "probe-tools", "store:redis", "setting:conversations:redis", "setting:checkpoint:redis"
)

_WAIT_SECONDS = 20
_CALL = f'{{input: {{text: .message, unseen: .turn.lines}}, tools: ["{ASK}", "{HOLD}"]}}'


async def _turn_s_call_started(api: ApiClient, seen: set[str]) -> None:
    """Return once a route turn's model call whose run is not in ``seen`` has started."""

    async def started() -> bool:
        return any(
            row["door"] == "api:conversations-messages" and row["runId"] not in seen
            for row in await model_call_rows(api)
        )

    await wait_for_async(started, deadline=SESSION_DEADLINE, message="the turn's model call never started")


async def test_a_paused_turn_s_end_is_delivered_to_its_address(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    saved = await registered_preset(api, uniq("saved_call"), MODEL_CALL_TOOL, {"tools": [ASK]})
    identity, sender, question, end = uniq("line"), uniq("sender"), uniq("question"), uniq("the end")
    llm_stub.reset()
    llm_stub.script([asking(question), {"content": end}])

    async with recording_route(
        api,
        slug(uniq, "mc-paused-route"),
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="tool",
        target_name=saved,
        runs_as=key.key_id,
    ):
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="go")
        item = await pending_with(api, question)
        assert channel_acts(stack, sender, "notify") == []
        await answer(api, item["interaction_id"], "go on")
        (delivered,) = await wait_channel_acts(stack, sender, "notify")

    assert delivered["message"] == end


async def test_a_message_while_a_question_to_a_person_is_open_withdraws_it_and_is_answered(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route, user, question = slug(uniq, "mc-open-route"), uniq("mc-user"), uniq("question")
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id, start_expr={"content": _CALL})
    llm_stub.reset()
    llm_stub.script([asking(question), {"content": "answered anyway"}])

    await route_message(api, route, user, uniq("first"), wait_seconds=0)
    interaction_id = (await pending_with(api, question))["interaction_id"]
    second = await route_message(api, route, user, uniq("second"), wait_seconds=_WAIT_SECONDS)

    assert second["answer"]["answer"] == "answered anyway"
    await left_the_inbox(api, interaction_id)
    assert tool_messages(sent_messages(llm_stub)) == [f"withdrawn: {LATER_CALL_CAUSE}"]


async def test_a_message_a_program_holds_while_a_question_is_open_is_handed_at_the_next_turn(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route, user, question = slug(uniq, "mc-holding-route"), uniq("mc-user"), uniq("question")
    program = f"if ($parked | length) > 0 then null else {_CALL} end"
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id, start_expr={"content": program})
    first, kept, third = uniq("first"), uniq("kept"), uniq("third")
    llm_stub.reset()
    llm_stub.script([asking(question), {"content": "the first's end"}, {"content": "caught up"}])

    await route_message(api, route, user, first, wait_seconds=0)
    interaction_id = (await pending_with(api, question))["interaction_id"]
    silent = await route_message(api, route, user, kept, wait_seconds=0)
    await route_outcome(api, route, silent["message_id"])
    assert interaction_id in await pending_ids(api)
    assert len(llm_stub.requests) == 1
    await answer(api, interaction_id, "go on")
    await row_with(api, interaction_id, "continuation")
    answered = await route_message(api, route, user, third, wait_seconds=_WAIT_SECONDS)

    assert answered["answer"]["answer"] == "caught up"
    users = [message_text(message) for message in sent_messages(llm_stub) if message["role"] == "user"]
    assert users == [first, kept, third]


async def test_a_turn_stopped_while_its_call_waits_on_a_resuming_run_hands_its_message_on(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route, user = slug(uniq, "mc-waiting-route"), uniq("mc-user")
    question, hold = uniq("question"), uniq("hold")
    await api_route(
        api,
        route,
        "tool",
        MODEL_CALL_TOOL,
        key.key_id,
        start_expr={"content": _CALL},
        overlap={"running": "cancel", "deliver": "all"},
    )
    first, waiting, newer, sent = uniq("first"), uniq("waiting"), uniq("newer"), uniq("operator")
    llm_stub.reset()
    llm_stub.script([asking(question), holding(hold), {"content": "the first's end"}, {"content": "caught up"}])

    thread_id = (await route_message(api, route, user, first, wait_seconds=0))["thread_id"]
    await answer(api, (await pending_with(api, question))["interaction_id"], "go on")
    await held(stack, hold)
    await operator_sends(api, route, thread_id, sent)
    seen = await seen_runs(api)
    stopped = await route_message(api, route, user, waiting, wait_seconds=0)
    await _turn_s_call_started(api, seen)
    last = await route_message(api, route, user, newer, wait_seconds=0)
    assert (await route_outcome(api, route, stopped["message_id"]))["answer_status"] == "superseded"
    stack.infra.redis.release(hold)

    assert (await route_outcome(api, route, last["message_id"]))["answer"] == "caught up"
    messages = sent_messages(llm_stub)
    users = [message_text(message) for message in messages if message["role"] == "user"]
    assert users == [first, f"{waiting}\n\n{newer}"]
    assert [message_text(message) for message in messages].count(sent) == 1
