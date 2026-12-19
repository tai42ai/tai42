"""A structured event posted to an agent- or a session-targeted route, through the api door, on the fake kind.

The event is an input of the session of the thread it names: its text the event as JSON with no start program, and
what the route's start program builds from the payload's ``event`` with one; the session's answer goes to the thread's
address. An event naming a thread the route does not hold is refused ``404``, and one posted in a manual period starts
no turn and is handed to the session's next turn as a ``user`` line of its JSON.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import route_message
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_route_targets import route_owner, route_session, routed_session_target
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "setting:conversations:redis", "store:redis"
)


def _event(uniq: Callable[[str], str], **payload: Any) -> dict[str, Any]:
    return {"event_id": uniq("evt"), "kind": "provider.update", "payload": payload}


def _event_text(posted: dict[str, Any]) -> str:
    """The event as the session's input carries it: its id, kind and payload as JSON."""
    return json.dumps({"id": posted["event_id"], "kind": posted["kind"], "payload": posted["payload"]})


async def _post_event(api: ApiClient, route: str, user: str, posted: dict[str, Any]) -> None:
    await api.post(f"/api/conversations/{route}/events", json={"address": user, "event": posted}, expect=202)


async def test_an_event_is_an_input_of_the_thread_s_session_as_its_json_and_answered_at_the_address(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await routed_session_target(api, uniq, runs_as, target_kind, kind_settings={})
    user = uniq("event-user")
    await route_message(api, route, user, "hello", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: hello"
    posted = _event(uniq, n=1)

    await _post_event(api, route, user, posted)

    received = await event(api, session_id, "input.received", count=2)
    assert received["data"]["text"] == _event_text(posted)
    assert received["data"]["reply_to"]["route"] == route
    assert await turn_reply(api, session_id, count=2) == f"echo: {_event_text(posted)}"
    final = (await events_named(api, session_id, "message.final"))[1]
    reply = await api.get(f"/api/conversations/{route}/messages/session-{session_id}-{final['seq']}")
    assert (reply["answer_status"], reply["answer"]) == ("answered", f"echo: {_event_text(posted)}")


async def test_the_start_program_builds_an_event_s_input_from_the_payload_s_event(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    start = {"content": r'{text: (if .event then "event \(.event.kind) \(.event.payload.n)" else .message end)}'}
    route, target = await routed_session_target(api, uniq, runs_as, target_kind, kind_settings={}, start_expr=start)
    user = uniq("event-user")
    await route_message(api, route, user, "hello", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: hello"

    await _post_event(api, route, user, _event(uniq, n=7))

    assert await turn_reply(api, session_id, count=2) == "echo: event provider.update 7"


async def test_an_event_naming_a_thread_the_route_does_not_hold_is_refused_404(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, _target = await routed_session_target(api, uniq, runs_as, target_kind, kind_settings={})

    refused = await refusal_of(
        api,
        "POST",
        f"/api/conversations/{route}/events",
        json={"address": uniq("no-thread-user"), "event": _event(uniq)},
    )

    assert refused == (404, f"no thread for address on conversation route {route!r}")


async def test_an_event_in_a_manual_period_starts_no_turn_and_is_the_next_turn_s_user_line(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await routed_session_target(api, uniq, runs_as, target_kind, kind_settings={"show_unseen": True})
    user = uniq("event-user")
    sent = await route_message(api, route, user, "hello", wait_seconds=0)
    thread_id = sent["thread_id"]
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: hello"
    posted = _event(uniq, n=2)

    await api.put(f"/api/conversations/{route}/thread/mode", json={"thread_id": thread_id, "mode": "manual"})
    await _post_event(api, route, user, posted)
    await api.put(f"/api/conversations/{route}/thread/mode", json={"thread_id": thread_id, "mode": "agent"})
    await route_message(api, route, user, "back", wait_seconds=0)

    assert await turn_reply(api, session_id, count=2) == f"echo: back [user: {_event_text(posted)}]"
    assert [frame["data"]["text"] for frame in await events_named(api, session_id, "input.received")] == [
        "hello",
        "back",
    ]
