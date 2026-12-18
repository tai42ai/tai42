"""The in-process conversation door tools — ``send_conversation_message`` and
``send_conversation_event`` — driven from inside a run on the real multi-worker bridge stack.

A run posts into a conversation without holding a route key: the turn runs AS the route's execution
key, the principal the run acts as is the accountable principal recorded on the submission, and
the answer is delivered by the route's own configured delivery (its callback / poll record), never
inline to the calling tool.

Over ``bridge_stack`` (access control ON, the redis conversations backend, a live turn engine):

- ``test_message_door_posts_under_the_run_identity_and_answers_by_the_route_own_delivery`` — a run
  calls the message door; the tool returns only a receipt (never the answer), the route's own record
  carries the answer, and the accountable principal on the record is the principal the RUN acts as,
  not the route's runs_as key.
- ``test_event_door_delivers_onto_an_existing_thread_and_the_turn_runs`` — a run calls the event
  door against an existing thread of a tool route; the target turn runs the event.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:identity",
    "probe-tools",
    "setting:seeded-access-control",
    "setting:conversations:redis",
    "setting:tool:builtin-doors",
)

# The principal the seeded bridge root key (``bridge-root``) acts as — the run-tool dispatch's acting
# principal, and so the accountable principal the door records (distinct from any route runs_as key a
# spec mints).
_RUN_PRINCIPAL = "bridge-owner"

# An https callback with nothing behind it: the answer still lands on the route's record (poll),
# the delivery attempt merely fails — so the record is the route's own delivery, never inline.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"


def _root_api(bridge_stack: tuple[TaiStack, str]) -> ApiClient:
    stack, root_token = bridge_stack
    return stack.api(stack.port_b).with_token(root_token)


async def _mint_key(api: ApiClient, user_id: str) -> None:
    await api.post(
        "/api/auth/api-keys", json={"user_id": user_id, "description": "e2e door key", "scopes": ["e2e-all"]}
    )


async def _create_tool_api_route(api: ApiClient, *, route_name: str, tool: str, runs_as: str, **jqs: Any) -> None:
    body: dict[str, Any] = {
        "door": "api:conversations-messages",
        "target_kind": "tool",
        "target_name": tool,
        "runs_as": runs_as,
        "callback_url": _UNREACHABLE_CALLBACK,
    }
    for name, content in jqs.items():
        body[name] = {"content": content}
    await api.post(f"/api/conversations/{route_name}", json=body, expect=200)


async def _run_tool(api: ApiClient, tool_name: str, arguments: dict[str, Any]) -> dict:
    """The finished run's own value: the sync door's answer must be a ``result``."""
    answer = await api.post("/api/run-tool", json={"tool_name": tool_name, "arguments": arguments}, expect=200)
    assert answer["kind"] == "result", answer
    return answer["result"]


@pytest.mark.needs("setting:seeded-key-id=bridge-root")
async def test_message_door_posts_under_the_run_identity_and_answers_by_the_route_own_delivery(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    route_name = uniq("md-route").replace("_", "-")
    route_key = uniq("md-routekey")
    await _mint_key(api, route_key)
    await _create_tool_api_route(
        api,
        route_name=route_name,
        tool="e2e_echo",
        runs_as=route_key,
        start_expr="{payload: .message}",
        reply_expr=".",
    )

    text = uniq("md-text")
    receipt = await _run_tool(
        api, "send_conversation_message", {"route_name": route_name, "external_user_id": uniq("md-user"), "text": text}
    )
    # The tool returns a receipt only — never the answer inline.
    assert set(receipt) == {"message_id", "thread_id"}, receipt
    message_id = receipt["message_id"]

    # The route answered by its OWN delivery: the answer lands on the route's record.
    async def _answered() -> dict | None:
        record = await api.get(f"/api/conversations/{route_name}/messages/{message_id}")
        return record if record.get("answer_status") == "answered" else None

    record = await wait_for_async(_answered, deadline=20.0, message="the route turn never answered on its own record")
    # The accountable principal is the principal the RUN acts as, not the route's runs_as key.
    assert record["caller_principal"] == _RUN_PRINCIPAL, record
    assert record["caller_principal"] != route_key, record


@pytest.mark.needs("store:redis")
async def test_event_door_delivers_onto_an_existing_thread_and_the_turn_runs(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = bridge_stack
    api = _root_api(bridge_stack)
    route_name = uniq("ed-route").replace("_", "-")
    route_key = uniq("ed-routekey")
    await _mint_key(api, route_key)
    # The target records its ``marker`` kwarg; the route maps an event's payload marker, else the
    # message text, so both the thread-minting message and the event run the same probe.
    await _create_tool_api_route(
        api,
        route_name=route_name,
        tool="e2e_extras_probe",
        runs_as=route_key,
        start_expr="{marker: (if .event then .event.payload.marker else .message end)}",
    )

    # A first message mints the thread the event will address.
    opened = await _run_tool(
        api,
        "send_conversation_message",
        {"route_name": route_name, "external_user_id": uniq("ed-user"), "text": uniq("ed-open")},
    )
    thread_id = opened["thread_id"]

    # The event door delivers a structured event onto that EXISTING thread; the target turn runs it.
    marker = uniq("ed-evt")
    await _run_tool(
        api,
        "send_conversation_event",
        {
            "route_name": route_name,
            "event": {"event_id": uniq("evt-id"), "kind": "e2e.probe", "payload": {"marker": marker}},
            "thread_id": thread_id,
        },
    )

    async def _ran() -> bool | None:
        return True if stack.records(f"extras:{marker}") else None

    await wait_for_async(_ran, deadline=20.0, message="the event turn never ran the target probe")
