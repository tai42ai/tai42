"""Each door deposits its own name and its own thread, read by a tool from inside the run it started.

Over ``doors_stack`` (access control off) the probe ``e2e_door_context`` records the ambient
context's door and thread and the run's acting principal from the process that ran it. Every door
binds the ``deployment`` principal:

- the request doors (``api:tools``, ``mcp``, ``sub-mcp``) and the record doors (``schedule``,
  ``hook``, ``trigger-link``) deposit their name and no thread;
- a conversation route's turn, on the stub channel's ``channel:stub`` door and on the API's
  ``api:conversations-messages`` door, deposits the door's name and the message's conversation
  thread;
- a run that parked inside a conversation turn resumes under ``continuation`` with the thread the
  park captured.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.stack import TaiStack

from ._doors_support import SCHEDULE_INTERVAL_SECONDS, create_tool_route, record_key_expr, send_stub_inbound, slug

pytestmark = pytest.mark.needs("probe-tools", "setting:tool:e2e_door_context")

_PROBE = "e2e_door_context"
_PARK_PROBE = "e2e_door_context_park"


async def _observed(stack: TaiStack, key: str) -> dict[str, Any]:
    """The first context ``e2e_door_context`` recorded under ``key``."""
    return (await wait_decoded_records(stack, f"door_context:{key}"))[0]


async def _message_thread(api: ApiClient, route_name: str, message_id: str) -> str:
    record = await api.get(f"/api/conversations/{route_name}/messages/{message_id}")
    return record["thread_id"]


async def test_the_run_tool_door_deposits_its_name_and_no_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("api-tools")
    answer = await doors_stack.api().post("/api/run-tool", json={"tool_name": _PROBE, "arguments": {"record_key": key}})
    assert answer["kind"] == "result", answer
    observed = await _observed(doors_stack, key)
    assert (observed["door"], observed["thread"]) == ("api:tools", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


async def test_the_mcp_door_deposits_its_name_and_no_thread(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    key = uniq("mcp")
    async with doors_stack.mcp() as mcp:
        result = await mcp.call_tool(_PROBE, {"record_key": key})
    assert not result.is_error, result
    observed = await _observed(doors_stack, key)
    assert (observed["door"], observed["thread"]) == ("mcp", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("mutable", "setting:SUB_MCP_REDIS_URL")
async def test_a_sub_mcp_mount_deposits_its_door_and_no_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    mount = slug(uniq, "door-mount")
    key = uniq("sub-mcp")
    await api.post("/api/sub-mcp", json={"slug": mount, "tools": [_PROBE]})
    try:
        async with doors_stack.mcp(path=f"/app/{mount}") as mcp:
            result = await mcp.call_tool(_PROBE, {"record_key": key})
        assert not result.is_error, result
    finally:
        await api.delete(f"/api/sub-mcp/{mount}")
    observed = await _observed(doors_stack, key)
    assert (observed["door"], observed["thread"]) == ("sub-mcp", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_schedule_fire_deposits_its_door_and_no_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    key = uniq("schedule")
    schedule_name = uniq("door-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": _PROBE,
            "tool_kwargs": {"record_key": key},
            "cadence": {"kind": "interval", "every": SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": schedule_name,
        },
    )
    try:
        observed = await _observed(doors_stack, key)
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    assert (observed["door"], observed["thread"]) == ("schedule", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("store:redis")
async def test_a_hook_fire_deposits_its_door_and_no_thread(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    topic = slug(uniq, "door-topic")
    key = uniq("hook")
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": _PROBE,
            "tool_kwargs": {"record_key": key},
        },
    )
    fired = await api.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text
    observed = await _observed(doors_stack, key)
    assert (observed["door"], observed["thread"]) == ("hook", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("store:redis")
async def test_a_trigger_link_fire_deposits_its_door_and_no_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    topic = slug(uniq, "door-link-topic")
    key = uniq("trigger-link")
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": _PROBE,
            "tool_kwargs": {"record_key": key},
        },
    )
    link = await api.post("/api/hooks/trigger-links", json={"topic": topic, "ttl_seconds": None})
    fired = await ApiClient(doors_stack.origin()).request_raw("GET", f"/trigger/{link['token']}")
    assert fired.status_code == 200, fired.text
    observed = await _observed(doors_stack, key)
    assert (observed["door"], observed["thread"]) == ("trigger-link", None), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("store:redis", "setting:conversations:redis", "setting:tai42_e2e_fixtures.stub_channel")
async def test_a_channel_turn_deposits_its_door_and_the_conversation_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    route_name = slug(uniq, "door-stub-route")
    our_identity = slug(uniq, "door-stub-id")
    key = uniq("channel")
    await create_tool_route(
        api,
        route_name,
        door="channel:stub",
        tool=_PROBE,
        start_expr=record_key_expr(key),
        reply_expr="null",
        our_identity=our_identity,
    )
    message_id = await send_stub_inbound(doors_stack, uniq, our_identity)

    observed = await _observed(doors_stack, key)
    assert observed["door"] == "channel:stub", observed
    assert observed["thread"] == await _message_thread(api, route_name, message_id), observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_an_api_conversation_turn_deposits_its_door_and_the_conversation_thread(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    route_name = slug(uniq, "door-api-route")
    key = uniq("api-conversation")
    await create_tool_route(
        api,
        route_name,
        door="api:conversations-messages",
        tool=_PROBE,
        start_expr=record_key_expr(key),
        reply_expr="null",
        our_identity=None,
    )
    accepted = await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("door-user"), "text": uniq("door-text")},
        expect=202,
    )

    observed = await _observed(doors_stack, key)
    assert observed["door"] == "api:conversations-messages", observed
    assert observed["thread"] == accepted["thread_id"], observed
    assert observed["principal"] == DEPLOYMENT_PRINCIPAL, observed


@pytest.mark.needs(
    "kind:interactions",
    "store:redis",
    "setting:conversations:redis",
    "setting:tai42_e2e_fixtures.stub_channel",
    "setting:tool:e2e_door_context_park",
)
async def test_a_resume_deposits_continuation_with_the_thread_the_park_captured(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    route_name = slug(uniq, "door-park-route")
    our_identity = slug(uniq, "door-park-id")
    key = uniq("park")
    await create_tool_route(
        api,
        route_name,
        door="channel:stub",
        tool=_PARK_PROBE,
        start_expr=record_key_expr(key),
        reply_expr=".answer",
        our_identity=our_identity,
    )
    message_id = await send_stub_inbound(doors_stack, uniq, our_identity)

    (park,) = await wait_decoded_records(doors_stack, f"door_context_park:{key}")
    thread = await _message_thread(api, route_name, message_id)
    assert (park["door"], park["thread"]) == ("channel:stub", thread), park
    assert park["principal"] == DEPLOYMENT_PRINCIPAL, park

    answered = await api.post(f"/api/interactions/{park['interaction_id']}/answer", json={"answer": uniq("door-ans")})
    assert answered["status"] == "answered", answered

    (resumed,) = await wait_decoded_records(doors_stack, f"door_context_resume:{park['interaction_id']}")
    assert (resumed["door"], resumed["thread"]) == ("continuation", thread), resumed
    assert resumed["principal"] == DEPLOYMENT_PRINCIPAL, resumed
