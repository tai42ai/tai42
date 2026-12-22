"""A route that cancels on a newer message, on an agent- and on a session-targeted route, through the api door.

A newer message of the address stops the session's turn its earlier message started: a running turn and a waiting one
(its ask withdrawn ``stopped``) end ``turn.ended {stopped: true}``, the earlier message's sender is sent nothing for it,
and the newer message is answered. On a session two threads share, an earlier message still queued behind the other
thread's turn is dropped ``superseded`` with no turn and no text, its message a missed line of the newer one's turn,
and the other thread's turn runs on to its end.

The fake kind's turn calls the tool its input names through the bridge, so a turn runs for as long as its message's
call sleeps; its first turn answers nothing, so a stopped first turn leaves no text of its own.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import route_message
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named, input_ids, turn_reply
from tai42_e2e.session_route_targets import route_owner, route_session, routed_session_target
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:versioning", "probe-tools", "setting:agent-kind:e2e-fake-kind", "setting:conversations:redis", "store:redis"
)

_CANCELS = {"running": "cancel", "deliver": "one"}

#: What a turn whose message calls ``e2e_sleep`` answers: the bridge call's result.
_SLEPT = json.dumps({"ok": True, "result": "slept", "error": None})


def _sleeps(seconds: float) -> str:
    """A message whose turn calls ``e2e_sleep`` for ``seconds`` through the bridge."""
    return json.dumps({"tool": "e2e_sleep", "arguments": {"seconds": seconds}})


async def _unanswered(api: ApiClient, route: str, session_id: str, input_id: str) -> None:
    """The input's sender was sent no line for it: no reply record names the input."""
    owed = await api.request_raw("GET", f"/api/conversations/{route}/messages/session-{session_id}-input-{input_id}")
    assert owed.status_code == 404, owed.text


async def _queued(api: ApiClient, session_id: str, input_id: str) -> None:
    """Return once the input is logged as waiting on the session's queue."""

    async def logged() -> bool:
        return any(
            frame["data"]["input_id"] == input_id for frame in await events_named(api, session_id, "input.queued")
        )

    await wait_for_async(logged, deadline=SESSION_DEADLINE, message=f"input {input_id} never queued")


async def _answered(api: ApiClient, route: str, session_id: str, turn: int) -> dict[str, Any]:
    """Turn ``turn``'s final, read back from the route as answered."""
    (final,) = [frame for frame in await events_named(api, session_id, "message.final") if frame["turn"] == turn]
    reply = await api.get(f"/api/conversations/{route}/messages/session-{session_id}-{final['seq']}")
    assert reply["answer_status"] == "answered", reply
    return reply


async def test_a_newer_message_stops_the_running_turn_and_only_it_is_answered(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    script = {"input_calls": True, "replies_by_turn": [0, 1]}
    route, target = await routed_session_target(
        api, uniq, runs_as, target_kind, kind_settings=script, tools=["e2e_sleep"], overlap=_CANCELS
    )
    user = uniq("cancel-user")
    await route_message(api, route, user, _sleeps(20), wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    await event(api, session_id, "bridge.call")

    await route_message(api, route, user, _sleeps(0), wait_seconds=0)

    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    second = await turn_reply(api, session_id, count=2)
    assert second == _SLEPT
    inputs = await input_ids(api, session_id, 2)
    await _unanswered(api, route, session_id, inputs[_sleeps(20)])
    assert [frame["turn"] for frame in await events_named(api, session_id, "message.final")] == [2]
    assert (await _answered(api, route, session_id, 2))["answer"] == second


async def test_a_newer_message_stops_the_waiting_turn_and_withdraws_its_ask(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    script = {"ask": {"question": "Which one?"}}
    route, target = await routed_session_target(api, uniq, runs_as, target_kind, kind_settings=script, overlap=_CANCELS)
    user = uniq("cancel-user")
    await route_message(api, route, user, "first", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    asked = await event(api, session_id, "ask")

    await route_message(api, route, user, "second", wait_seconds=0)

    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": asked["data"]["ask_id"], "cause": "stopped"}
    second_ask = await event(api, session_id, "ask", count=2)
    await api.post(f"/api/interactions/{second_ask['data']['ask_id']}/answer", json={"answer": "this one"})
    await turn_reply(api, session_id, count=2)
    inputs = await input_ids(api, session_id, 2)
    await _unanswered(api, route, session_id, inputs["first"])
    assert [frame["turn"] for frame in await events_named(api, session_id, "message.final")] == [2]
    await _answered(api, route, session_id, 2)


async def test_a_queued_earlier_message_is_dropped_superseded_and_another_thread_s_turn_runs_on(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    script = {"input_calls": True, "show_unseen": True}
    route, session_id = await routed_session_target(
        api, uniq, runs_as, "session", kind_settings=script, tools=["e2e_sleep"], overlap=_CANCELS
    )
    other, user = uniq("other-user"), uniq("cancel-user")
    await route_message(api, route, other, _sleeps(20), wait_seconds=0)
    await event(api, session_id, "bridge.call")
    earlier, newer = _sleeps(0), _sleeps(0.1)
    await route_message(api, route, user, earlier, wait_seconds=0)
    await _queued(api, session_id, (await input_ids(api, session_id, 2))[earlier])

    await route_message(api, route, user, newer, wait_seconds=0)

    dropped = await event(api, session_id, "input.dropped")
    inputs = await input_ids(api, session_id, 3)
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (inputs[earlier], "superseded")
    first = await event(api, session_id, "turn.ended")
    assert first["data"]["stopped"] is False
    answered = await turn_reply(api, session_id, count=2)
    assert answered.endswith(f" [user: {earlier}]"), answered
    started = await events_named(api, session_id, "turn.started")
    assert [frame["data"]["input_id"] for frame in started] == [inputs[_sleeps(20)], inputs[newer]]
    await _unanswered(api, route, session_id, inputs[earlier])
