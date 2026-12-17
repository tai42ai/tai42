"""A dispatch of a tool declaring the ``model-call`` run kind is an outermost run of that kind at every door
whose row holds it.

Over ``doors_stack`` (access control off, every door served) the probe ``e2e_door_context_model_call``
declares ``model-call`` and records the door it ran under and the runs-index row it runs in; at each door —
``api:tools`` (a run and a background submit), ``mcp``, ``sub-mcp``, ``api:conversations-messages``, the stub
channel's door with a tool target, ``schedule``, ``hook``, ``trigger-link`` and a resume's ``continuation`` —
that row's ``kind`` is ``model-call`` under that door. A preset over the probe carries its base tool's kind.

Over ``run_tool_uncovered_doors_stack`` (access control on, the route left out of the seeded catch-all), a
credential-less request a public pin lets through to ``POST /api/run-tool`` is refused with the gate's one text for a
dispatch with no caller, and leaves no runs-index row.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.runs_index import row_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.tool_runs import run_refused, submit
from tai42_e2e.waiting import wait_for_async

from ._doors_support import SCHEDULE_INTERVAL_SECONDS, create_tool_route, record_key_expr, send_stub_inbound, slug
from .conftest import RUN_TOOL_ROUTE

pytestmark = pytest.mark.needs("probe-tools", "setting:tool:e2e_door_context_model_call")

_PROBE = "e2e_door_context_model_call"
_PARK_PROBE = "e2e_door_context_park_model_call"

# The gate's one refusal of an external dispatch with no caller bound.
_NO_CALLER = (403, "access denied: no caller identity for an external tool dispatch")


async def _observed(stack: TaiStack, record_key: str) -> dict[str, Any]:
    """The first reading ``e2e_door_context_model_call`` recorded under ``record_key``."""
    return (await wait_decoded_records(stack, f"door_context_model_call:{record_key}"))[0]


async def _assert_a_model_call_under(stack: TaiStack, observed: dict[str, Any], door: str) -> dict[str, Any]:
    assert observed["door"] == door, observed
    assert observed["run"] is not None, observed
    row = await row_of(stack.api(), observed["run"])
    assert (row["kind"], row["door"]) == ("model-call", door), row
    return row


async def test_a_model_call_through_the_tools_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    record_key = uniq("mc-api-tools")
    answer = await doors_stack.api().post(
        "/api/run-tool", json={"tool_name": _PROBE, "arguments": {"record_key": record_key}}
    )
    assert answer["kind"] == "result", answer
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "api:tools")


@pytest.mark.needs("kind:tool_runs")
async def test_a_model_call_submitted_for_background_execution_through_the_tools_door(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    record_key = uniq("mc-api-tool-runs")
    await submit(doors_stack.api(), _PROBE, {"record_key": record_key})
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "api:tools")


async def test_a_preset_over_a_model_call_tool_is_a_model_call(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    name = uniq("mc-preset")
    record_key = uniq("mc-preset-key")
    await api.post(
        "/api/presets",
        json={
            "name": name,
            "base_tool": _PROBE,
            "description": "a saved model call",
            "fixed_kwargs": {"record_key": record_key},
        },
    )
    answer = await api.post("/api/run-tool", json={"tool_name": name, "arguments": {}})
    assert answer["kind"] == "result", answer
    row = await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "api:tools")
    assert row["preset"] == name, row


async def test_a_model_call_through_the_mcp_door(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    record_key = uniq("mc-mcp")
    async with doors_stack.mcp() as mcp:
        result = await mcp.call_tool(_PROBE, {"record_key": record_key})
    assert not result.is_error, result
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "mcp")


@pytest.mark.needs("mutable", "setting:SUB_MCP_REDIS_URL")
async def test_a_model_call_through_a_sub_mcp_mount(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    mount = slug(uniq, "mc-mount")
    record_key = uniq("mc-sub-mcp")
    await api.post("/api/sub-mcp", json={"slug": mount, "tools": [_PROBE]})
    try:
        async with doors_stack.mcp(path=f"/app/{mount}") as mcp:
            result = await mcp.call_tool(_PROBE, {"record_key": record_key})
        assert not result.is_error, result
    finally:
        await api.delete(f"/api/sub-mcp/{mount}")
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "sub-mcp")


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_a_model_call_through_an_api_conversation_routes_tool_target(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    route_name = slug(uniq, "mc-api-route")
    record_key = uniq("mc-api-conversation")
    await create_tool_route(
        api,
        route_name,
        door="api:conversations-messages",
        tool=_PROBE,
        start_expr=record_key_expr(record_key),
        reply_expr="null",
        our_identity=None,
    )
    await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("mc-user"), "text": uniq("mc-text")},
        expect=202,
    )
    observed = await _observed(doors_stack, record_key)
    await _assert_a_model_call_under(doors_stack, observed, "api:conversations-messages")


@pytest.mark.needs("store:redis", "setting:conversations:redis", "setting:tai42_e2e_fixtures.stub_channel")
async def test_a_model_call_through_the_stub_channels_tool_target(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    route_name = slug(uniq, "mc-stub-route")
    our_identity = slug(uniq, "mc-stub-id")
    record_key = uniq("mc-channel")
    await create_tool_route(
        doors_stack.api(),
        route_name,
        door="channel:stub",
        tool=_PROBE,
        start_expr=record_key_expr(record_key),
        reply_expr="null",
        our_identity=our_identity,
    )
    await send_stub_inbound(doors_stack, uniq, our_identity)
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "channel:stub")


@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_model_call_through_a_schedule_fire(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    record_key = uniq("mc-schedule")
    schedule_name = slug(uniq, "mc-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": _PROBE,
            "tool_kwargs": {"record_key": record_key},
            "cadence": {"kind": "interval", "every": SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": schedule_name,
        },
    )
    try:
        observed = await _observed(doors_stack, record_key)
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    await _assert_a_model_call_under(doors_stack, observed, "schedule")


async def _register_hook(api: ApiClient, topic: str, tool: str, record_key: str) -> None:
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": tool,
            "tool_kwargs": {"record_key": record_key},
        },
    )


@pytest.mark.needs("store:redis")
async def test_a_model_call_through_a_hook_fire(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    topic = slug(uniq, "mc-topic")
    record_key = uniq("mc-hook")
    await _register_hook(doors_stack.api(), topic, _PROBE, record_key)
    fired = await ApiClient(doors_stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "hook")


@pytest.mark.needs("store:redis")
async def test_a_model_call_through_a_trigger_link_fire(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    topic = slug(uniq, "mc-link-topic")
    record_key = uniq("mc-trigger-link")
    await _register_hook(api, topic, _PROBE, record_key)
    link = await api.post("/api/hooks/trigger-links", json={"topic": topic, "ttl_seconds": None})
    fired = await ApiClient(doors_stack.origin()).request_raw("GET", f"/trigger/{link['token']}")
    assert fired.status_code == 200, fired.text
    await _assert_a_model_call_under(doors_stack, await _observed(doors_stack, record_key), "trigger-link")


@pytest.mark.needs("kind:interactions", "store:redis", "setting:tool:e2e_door_context_park_model_call")
async def test_a_model_call_continuation_through_a_resume(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = doors_stack.api()
    topic = slug(uniq, "mc-park-topic")
    record_key = uniq("mc-park")
    await _register_hook(api, topic, _PARK_PROBE, record_key)
    fired = await ApiClient(doors_stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text
    (park,) = await wait_decoded_records(doors_stack, f"door_context_park_model_call:{record_key}")

    answered = await api.post(f"/api/interactions/{park['interaction_id']}/answer", json={"answer": uniq("mc-answer")})
    assert answered["status"] == "answered", answered

    (resumed,) = await wait_decoded_records(doors_stack, f"door_context_resume_model_call:{park['interaction_id']}")
    await _assert_a_model_call_under(doors_stack, resumed, "continuation")


def _unbound_probe_rows(stack: TaiStack) -> int:
    """The runs-index rows of the probe that carry no principal."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM run_index WHERE tool_name = %s AND principal IS NULL", (_PROBE,))
        (count,) = cur.fetchone() or (0,)
    return int(count)


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
async def test_a_credential_less_request_a_public_pin_lets_through_to_the_tools_door_is_refused_with_no_row(
    run_tool_uncovered_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = run_tool_uncovered_doors_stack
    root = stack.api()
    anonymous = ApiClient(stack.base_url())
    record_key = uniq("mc-no-caller")
    await root.post("/api/auth/public-routes", json={"url": RUN_TOOL_ROUTE})
    try:

        async def let_through() -> tuple[int, str] | None:
            answer = await run_refused(anonymous, _PROBE, record_key=record_key)
            return answer if answer[0] != 401 else None

        refused = await wait_for_async(let_through, deadline=30.0, message="the public pin never let a request through")
    finally:
        await root.delete("/api/auth/public-routes", json={"url": RUN_TOOL_ROUTE})
    assert refused == _NO_CALLER
    assert _unbound_probe_rows(stack) == 0
