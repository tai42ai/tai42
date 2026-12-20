"""A schedule, a hook and a trigger link's hook whose target is a session or an agent, on the fake kind.

Each fire is one input of the session under the record's door and key. An agent target's first fire opens a session
whose ``origin`` names the record and the key it opened for, and the next fire goes to the same session; a hook's two
subject keys open two sessions, and a fire after its session ended opens a new one. A hook's start program builds the
whole input and its null delivers none; with neither a program nor a stored input the payload is the input's JSON text.
A trigger link's tool arguments reach no session. A run-once schedule at an agent opens the caller's own session, its
``origin`` null and its input's door ``api:schedules``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_rows import record_opened_rows, state
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.session_store import stored_events_named
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: A whole-second schedule interval: a scheduler re-arms on integer seconds.
_SCHEDULE_INTERVAL_SECONDS = 2


def _slug(uniq: Callable[[str], str], prefix: str) -> str:
    return uniq(prefix).replace("_", "-")


async def _hook(api: ApiClient, name: str, runs_as: str, target_kind: str, target_name: str, **fields: Any) -> None:
    body = {"name": name, "topic": name, "target_kind": target_kind, "target_name": target_name, "runs_as": runs_as}
    await api.post("/api/hooks", json={**body, **fields})


async def _fire(stack: TaiStack, topic: str, payload: dict[str, Any]) -> None:
    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json=payload)
    assert fired.status_code == 200, fired.text


async def _recorded_inputs(stack: TaiStack, session_id: str, count: int) -> list[dict[str, Any]]:
    """The session's first ``count`` ``input.received`` events' data, read from the log of record: a schedule firing
    faster than the attach's stream block keeps the attach from going idle while it fires."""

    async def recorded() -> list[dict[str, Any]] | None:
        received = stored_events_named(stack, session_id, "input.received")
        return received[:count] if len(received) >= count else None

    return await wait_for_async(
        recorded, deadline=SESSION_DEADLINE, message=f"session {session_id} never recorded {count} input(s)"
    )


async def _received(api: ApiClient, session_id: str, count: int) -> list[dict[str, Any]]:
    """The session's first ``count`` ``input.received`` frames' data, once they are logged."""
    await event(api, session_id, "input.received", count=count)
    return [frame["data"] for frame in await events_named(api, session_id, "input.received")][:count]


async def test_a_hook_at_an_agent_opens_one_session_for_its_key_and_a_new_one_after_it_ended(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    agent = await template(api, uniq)
    hook = _slug(uniq, "agent-hook")
    await _hook(api, hook, key.key_id, "agent", agent)

    await _fire(sessions_stack, hook, {"n": 1})
    (row,) = await record_opened_rows(api, "hook", hook)
    await _fire(sessions_stack, hook, {"n": 2})

    assert row["origin"] == {"record": {"kind": "hook", "name": hook}, "key": hook}
    received = await _received(api, row["id"], 2)
    assert [json.loads(data["text"]) for data in received] == [{"n": 1}, {"n": 2}]
    assert {data["door"] for data in received} == {"hook"}
    assert await turn_reply(api, row["id"], count=1) == 'echo: {"n": 1}'
    await close(api, row["id"])
    await state(api, row["id"], "closed")
    await _fire(sessions_stack, hook, {"n": 3})
    (fresh,) = [
        opened_row for opened_row in await record_opened_rows(api, "hook", hook, 2) if opened_row["id"] != row["id"]
    ]
    assert fresh["origin"] == row["origin"]
    assert [json.loads(data["text"]) for data in await _received(api, fresh["id"], 1)] == [{"n": 3}]


async def test_a_hook_s_two_subject_keys_open_two_sessions(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    agent = await template(api, uniq)
    hook = _slug(uniq, "keyed-hook")
    subject = {"target_kind": "agent", "target_name": agent, "kind": "person", "key_expr": {"content": ".who"}}
    await _hook(api, hook, key.key_id, "agent", agent, subject=subject)

    await _fire(sessions_stack, hook, {"who": "p-1"})
    await _fire(sessions_stack, hook, {"who": "p-2"})

    rows = await record_opened_rows(api, "hook", hook, 2)
    assert sorted(row["origin"]["key"] for row in rows) == ["p-1", "p-2"]
    assert len({row["id"] for row in rows}) == 2


async def test_a_hook_s_start_program_builds_the_input_of_a_session_target_and_its_null_delivers_none(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    session_id = await opened(api, await template(api, uniq))
    hook = _slug(uniq, "session-hook")
    program = {"content": 'if .skip then null else {text: ("from " + .who)} end'}
    await _hook(api, hook, key.key_id, "session", session_id, start_expr=program, input={"text": "unused"})

    await _fire(sessions_stack, hook, {"skip": True})
    await _fire(sessions_stack, hook, {"who": "p-1"})

    assert await turn_reply(api, session_id, count=1) == "echo: from p-1"
    (received,) = await _received(api, session_id, 1)
    assert (received["text"], received["door"]) == ("from p-1", "hook")
    assert len(await events_named(api, session_id, "input.received")) == 1
    await close(api, session_id)


@pytest.mark.needs("store:redis")
async def test_a_trigger_link_s_fire_of_a_hook_at_a_session_is_its_input_and_its_tool_arguments_reach_no_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    session_id = await opened(api, await template(api, uniq))
    hook = _slug(uniq, "linked-hook")
    await _hook(api, hook, key.key_id, "session", session_id)
    marker = uniq("link-argument")
    link = await api.post(
        "/api/hooks/trigger-links",
        json={"topic": hook, "ttl_seconds": None, "runs_as": key.key_id, "tool_kwargs": {"secret": marker}},
    )

    fired = await ApiClient(sessions_stack.origin()).request_raw("GET", f"/trigger/{link['token']}?x=one")
    assert fired.status_code == 200, fired.text

    (received,) = await _received(api, session_id, 1)
    assert received["door"] == "trigger-link"
    assert json.loads(received["text"])["x"] == "one"
    assert marker not in received["text"]
    await close(api, session_id)


# A fire on a backend whose job loop is not the serving loop takes no hold, so the walk starts the turn: fast here.
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process")
async def test_a_recurring_schedule_at_a_session_delivers_its_input_through_the_schedule_door(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_takeover_stack, uniq)
    api = key.api(sessions_takeover_stack.base_url())
    session_id = await opened(api, await template(api, uniq))
    name = _slug(uniq, "session-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "session",
            "target_name": session_id,
            "input": {"text": "tick"},
            "cadence": {"kind": "interval", "every": _SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": key.key_id,
        },
    )
    try:
        (received,) = await _recorded_inputs(sessions_takeover_stack, session_id, 1)
    finally:
        await api.delete(f"/api/schedules/{name}")

    assert (received["text"], received["door"]) == ("tick", "schedule")
    assert await turn_reply(api, session_id, count=1) == "echo: tick"
    await close(api, session_id)


# A fire on a backend whose job loop is not the serving loop takes no hold, so the walk starts the turn: fast here.
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process")
async def test_a_recurring_schedule_at_an_agent_opens_one_session_for_its_name_and_fires_into_it(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_takeover_stack, uniq)
    api = key.api(sessions_takeover_stack.base_url())
    agent = await template(api, uniq)
    name = _slug(uniq, "agent-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "agent",
            "target_name": agent,
            "input": {"text": "tick"},
            "cadence": {"kind": "interval", "every": _SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": key.key_id,
        },
    )
    try:
        (row,) = await record_opened_rows(api, "schedule", name)
        received = await _recorded_inputs(sessions_takeover_stack, row["id"], 2)
    finally:
        await api.delete(f"/api/schedules/{name}")

    assert row["origin"] == {"record": {"kind": "schedule", "name": name}, "key": name}
    assert [(data["text"], data["door"]) for data in received] == [("tick", "schedule"), ("tick", "schedule")]
    assert len(await record_opened_rows(api, "schedule", name)) == 1
    await close(api, row["id"])


async def test_a_run_once_schedule_at_an_agent_opens_the_caller_s_session_with_no_origin(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    agent = await template(api, uniq)

    fired = await api.post(
        "/api/schedules", json={"target_kind": "agent", "target_name": agent, "input": {"text": "once"}}
    )

    assert set(fired) == {"session_id", "input_id", "turn"}
    session_id = fired["session_id"]
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["agent"], detail["origin"]) == (agent, None)
    (received,) = await _received(api, session_id, 1)
    assert (received["input_id"], received["text"], received["door"]) == (fired["input_id"], "once", "api:schedules")
    assert await turn_reply(api, session_id, count=1) == "echo: once"
    await close(api, session_id)
