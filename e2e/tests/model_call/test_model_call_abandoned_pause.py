"""A paused model call whose takedown or give-up the platform could not complete, and the thread's next call.

Over ``model_call_bounds_stack``, whose pause index is reached through a relay the test severs, so the model call's
handlers fail until it is restored, and whose redelivery horizon is short: a kill past its bound and a resume past its
give-up's bound are each closed by the platform, its event once, the run's end delivered by it, and the next call ends
the step itself and is answered; a give-up that failed and is tried again ends the step with its own cause, which the
next call waits for. A route's thread deleted while a kill waits for a drive is written nothing by the kill.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from urllib.parse import urlencode

import pytest
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.thread_wait import UNHELD_STEP_CAUSE

from tai42_e2e.api_routes import api_route, route_message
from tai42_e2e.checkpoint_store import opened_checkpoint_store, thread_config
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.probe_records import record_values
from tai42_e2e.seeding import ROOT_KEY_ID
from tai42_e2e.session_setup import person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tcprelay import TcpRelay
from tai42_e2e_waiting import wait_for_async

from ._model_call_pause_support import (
    ASK,
    answer,
    asking,
    entries_on,
    held_drive,
    outcome_on,
    paused_on,
    pending_with,
    run_subject,
    step_ended,
)
from ._model_call_support import MODEL_CALL_TOOL, called, sent_messages, slug, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "mutable", "setting:checkpoint:redis")

# Past a resume's horizon, its give-up's after it, and the last of their backed-off attempts.
_BOUND_DEADLINE = 90.0


@contextlib.contextmanager
def _severed(relay: TcpRelay) -> Iterator[None]:
    """The pause index out of reach while the body runs."""
    relay.sever()
    try:
        yield
    finally:
        relay.restore()


async def _events_recorded(stack: TaiStack, uniq: Callable[[str], str], topic: str) -> str:
    """The record key a hook on the platform event ``topic`` records each event's interaction id under."""
    key = uniq("abandoned")
    await stack.api().post(
        "/api/hooks",
        json={
            "name": slug(uniq, "mc-abandoned-hook"),
            "topic": topic,
            "target_kind": "tool",
            "target_name": "e2e_record",
            "start_expr": {"content": f'{{key: "{key}", value: .interaction_id}}'},
            "runs_as": ROOT_KEY_ID,
        },
    )
    return key


async def _event_of(stack: TaiStack, key: str, interaction_id: str) -> None:
    """Return once the event naming ``interaction_id`` is recorded under ``key``."""

    async def recorded() -> bool:
        return interaction_id in record_values(stack, key)

    await wait_for_async(recorded, deadline=_BOUND_DEADLINE, message=f"no event of {interaction_id}")


async def _logged(stack: TaiStack, line: str, *, times: int = 1) -> None:
    """Return once the processes of ``stack`` logged ``line`` ``times`` times."""

    async def logged() -> bool:
        seen = sum(
            handle.log_path.read_text(encoding="utf-8", errors="replace").count(line)
            for handle in stack.procs.values()
            if handle.log_path.exists()
        )
        return seen >= times

    await wait_for_async(logged, deadline=_BOUND_DEADLINE, message=f"{line!r} was not logged {times} times")


@pytest.mark.timeout(240)
async def test_a_step_whose_kill_reached_its_bound_is_ended_by_the_next_call(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, relay = model_call_bounds_stack
    api = person(stack, uniq)
    subject, thread = run_subject(uniq("killed")), uniq("thread")
    events = await _events_recorded(stack, uniq, "interactions_kill_abandoned")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread, "subject": subject})
    )
    with _severed(relay):
        await api.post(f"/api/interactions/{interaction_id}/cancel")
        await _event_of(stack, events, interaction_id)
    assert await entries_on(stack, subject) == []
    body = await called(api, {"input": text_input(uniq("second")), "thread": thread})

    assert body["answer"] == "second answer"
    assert tool_messages(sent_messages(llm_stub)) == [f"withdrawn: {UNHELD_STEP_CAUSE}"]
    assert record_values(stack, events).count(interaction_id) == 1


@pytest.mark.timeout(240)
async def test_a_step_whose_give_up_reached_its_bound_is_ended_by_the_next_call(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, relay = model_call_bounds_stack
    api = person(stack, uniq)
    subject, thread = run_subject(uniq("given-up")), uniq("thread")
    events = await _events_recorded(stack, uniq, "interactions_resume_abandoned")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread, "subject": subject})
    )
    with _severed(relay):
        await answer(api, interaction_id, "never driven")
        await _event_of(stack, events, interaction_id)
    await outcome_on(stack, subject, "failed")
    body = await called(api, {"input": text_input(uniq("second")), "thread": thread})

    assert body["answer"] == "second answer"
    assert tool_messages(sent_messages(llm_stub)) == [f"withdrawn: {UNHELD_STEP_CAUSE}"]
    assert record_values(stack, events).count(interaction_id) == 1


@pytest.mark.timeout(240)
async def test_a_give_up_that_failed_once_is_waited_for_and_its_cause_stands_in_the_question_s_place(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, relay = model_call_bounds_stack
    api = person(stack, uniq)
    thread = uniq("thread")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread})
    )
    with _severed(relay):
        await answer(api, interaction_id, "never driven")
        await _logged(stack, f"give-up of interaction {interaction_id} failed")
    body = await called(api, {"input": text_input(uniq("second")), "thread": thread})

    assert body["answer"] == "second answer"
    (ended,) = tool_messages(sent_messages(llm_stub))
    assert ended.startswith(f"withdrawn: Resume of interaction '{interaction_id}' was abandoned"), ended


@pytest.mark.needs("setting:conversations:redis")
async def test_a_route_s_thread_deleted_while_a_kill_waits_for_a_drive_is_written_nothing(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, _relay = model_call_bounds_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route, question = slug(uniq, "mc-deleted-route"), uniq("question")
    store = stack.resources.checkpoint_redis_url
    assert store is not None
    await api_route(
        api,
        route,
        "tool",
        MODEL_CALL_TOOL,
        key.key_id,
        start_expr={"content": f'{{input: {{text: .message}}, tools: ["{ASK}"]}}'},
    )
    llm_stub.reset()
    llm_stub.script([asking(question)])

    sent = await route_message(api, route, uniq("mc-user"), uniq("first"), wait_seconds=0)
    interaction_id = (await pending_with(api, question))["interaction_id"]
    thread_id = sent["thread_id"]
    stored = stored_thread_name(key.owner_id, thread_id)
    async with held_drive(stack, interaction_id):
        await api.post(f"/api/interactions/{interaction_id}/cancel")
        await api.delete(f"/api/conversations/{route}/thread?{urlencode({'thread_id': thread_id})}")
        # The kill's own attempt, then its first redelivery.
        await _logged(stack, f"kill of {interaction_id}: a live drive holds it", times=2)
    await step_ended(stack, thread_key("redis", stored))

    async with opened_checkpoint_store("redis", store) as (saver, _ledger, _resource):
        assert await saver.aget_tuple(thread_config(stored)) is None
