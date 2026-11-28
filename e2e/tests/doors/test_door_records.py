"""Every record a turn or a fire writes names its door by the registry's name.

Over ``doors_stack``, ``state_merge`` writes a subject's record through each door, and the write
ledger's origin names the door the write entered through — a name ``GET /api/doors`` serves:

- a direct tool run (``api:tools``), a schedule's fire (``schedule``), a webhook's fire (``hook``)
  and a trigger link's fire (``trigger-link``), each keyed on the subject the door carries;
- a stub channel turn (``channel:stub``) and an API conversation turn
  (``api:conversations-messages``), keyed on the turn's thread; the route record and the message
  record of each turn carry the same name.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._doors_support import (
    SCHEDULE_INTERVAL_SECONDS,
    create_tool_route,
    send_stub_inbound,
    served_doors,
    slug,
    state_record_path,
)

pytestmark = pytest.mark.needs("kind:states", "setting:tool:state_merge")

_MERGE = "state_merge"


def _job_subject(key: str) -> dict[str, str]:
    return {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": key}


async def _declare_state(api: ApiClient, name: str, kind: str) -> None:
    await api.put(
        f"/api/states/{name}",
        json={
            "description": "e2e door-named status",
            "schema": {"type": "object", "properties": {"last": {"type": "string"}}},
            "subject_kinds": [kind],
            "default_subject_kind": kind,
        },
    )


async def _only_subject(api: ApiClient, state: str) -> dict[str, str]:
    async def written() -> dict[str, str] | None:
        subjects = (await api.get(f"/api/states/{state}/subjects"))["subjects"]
        return subjects[0]["subject"] if subjects else None

    return await wait_for_async(written, deadline=30.0, message=f"no record of {state!r} was written")


async def _wait_record(api: ApiClient, state: str, subject: dict[str, str]) -> None:
    async def written() -> dict[str, Any] | None:
        return await api.get(state_record_path(state, subject))

    await wait_for_async(written, deadline=30.0, message=f"the record of {state!r} for {subject!r} was never written")


async def _assert_ledgered_door(api: ApiClient, state: str, subject: dict[str, str], door: str) -> None:
    """The subject's write ledger names ``door``, and ``door`` is a name the registry serves."""
    writes = (await api.get(f"{state_record_path(state, subject)}/writes"))["items"]
    assert writes, f"the write to {state!r} left no ledger row"
    assert {write["origin"]["door"] for write in writes} == {door}, writes
    assert door in await served_doors(api)


async def _register_merge_hook(api: ApiClient, *, topic: str, state: str, mark: str, execution_key: str) -> None:
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "tool": _MERGE,
            "tool_kwargs": {"state": state, "patch": {"last": mark}},
            "execution_key": execution_key,
            "subject": {
                "target_kind": "agent",
                "target_name": "a-42",
                "kind": "job",
                "key_expr": {"content": ".key"},
            },
        },
    )


async def test_a_direct_tool_run_records_the_run_tool_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    state = uniq("door_api_tools")
    await _declare_state(api, state, "job")
    subject = _job_subject(uniq("job"))
    answer = await api.post(
        "/api/run-tool",
        json={"tool_name": _MERGE, "arguments": {"state": state, "patch": {"last": "run"}}, "subject": subject},
    )
    assert answer["kind"] == "result", answer
    await _assert_ledgered_door(api, state, subject, "api:tools")


@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_schedule_fire_records_the_schedule_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    state = uniq("door_schedule")
    await _declare_state(api, state, "job")
    subject = _job_subject(uniq("job"))
    schedule_name = uniq("door-schedule")
    await api.post(
        "/api/schedules",
        json={
            "tool_name": _MERGE,
            "tool_kwargs": {"state": state, "patch": {"last": "tick"}},
            "subject": subject,
            "cadence": {"kind": "interval", "every": SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": schedule_name,
        },
    )
    try:
        await _wait_record(api, state, subject)
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    await _assert_ledgered_door(api, state, subject, "schedule")


@pytest.mark.needs("store:redis")
async def test_a_hook_fire_records_the_hook_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    state = uniq("door_hook")
    await _declare_state(api, state, "job")
    key = uniq("job")
    topic = slug(uniq, "door-rec-topic")
    await _register_merge_hook(api, topic=topic, state=state, mark="hook", execution_key=uniq("door-rec-exec"))
    fired = await api.request_raw("POST", f"/universal_webhook/{topic}", json={"key": key})
    assert fired.status_code == 200, fired.text
    subject = _job_subject(key)
    await _wait_record(api, state, subject)
    await _assert_ledgered_door(api, state, subject, "hook")


@pytest.mark.needs("store:redis")
async def test_a_trigger_link_fire_records_the_trigger_link_door(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    state = uniq("door_trigger_link")
    await _declare_state(api, state, "job")
    key = uniq("job")
    topic = slug(uniq, "door-rec-link-topic")
    execution_key = uniq("door-rec-link-exec")
    await _register_merge_hook(api, topic=topic, state=state, mark="link", execution_key=execution_key)
    link = await api.post(
        "/api/hooks/trigger-links", json={"topic": topic, "ttl_seconds": None, "execution_key": execution_key}
    )
    fired = await ApiClient(doors_stack.origin()).request_raw("POST", f"/trigger/{link['token']}", json={"key": key})
    assert fired.status_code == 200, fired.text
    subject = _job_subject(key)
    await _wait_record(api, state, subject)
    await _assert_ledgered_door(api, state, subject, "trigger-link")


def _merge_expr(state: str) -> str:
    """The ``start_expr`` that merges a turn's inbound text onto the subject's record of ``state``."""
    return f'{{state: "{state}", patch: {{last: .message}}}}'


async def _assert_turn_records(api: ApiClient, route_name: str, message_id: str, state: str, door: str) -> None:
    """The route, the message and the state record the turn wrote all name ``door``."""
    assert (await api.get(f"/api/conversations/{route_name}"))["door"] == door
    assert (await api.get(f"/api/conversations/{route_name}/messages/{message_id}"))["door"] == door
    subject = await _only_subject(api, state)
    assert subject["kind"] == "thread", subject
    await _assert_ledgered_door(api, state, subject, door)


@pytest.mark.needs("store:redis", "setting:conversations:redis", "setting:tai42_e2e_fixtures.stub_channel")
async def test_a_channel_turn_records_the_channel_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    state = uniq("door_channel")
    await _declare_state(api, state, "thread")
    route_name = slug(uniq, "door-rec-stub-route")
    our_identity = slug(uniq, "door-rec-stub-id")
    await create_tool_route(
        api,
        route_name,
        door="channel:stub",
        tool=_MERGE,
        start_expr=_merge_expr(state),
        reply_expr="null",
        our_identity=our_identity,
    )
    message_id = await send_stub_inbound(doors_stack, uniq, our_identity)
    await _assert_turn_records(api, route_name, message_id, state, "channel:stub")


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_an_api_conversation_turn_records_the_conversation_messages_door(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    state = uniq("door_api_conversation")
    await _declare_state(api, state, "thread")
    route_name = slug(uniq, "door-rec-api-route")
    await create_tool_route(
        api,
        route_name,
        door="api:conversations-messages",
        tool=_MERGE,
        start_expr=_merge_expr(state),
        reply_expr="null",
        our_identity=None,
    )
    accepted = await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("door-rec-user"), "text": uniq("door-rec-text")},
        expect=202,
    )
    await _assert_turn_records(api, route_name, accepted["message_id"], state, "api:conversations-messages")
