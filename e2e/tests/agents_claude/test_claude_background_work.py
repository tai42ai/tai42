"""Background work of a ``claude_code`` engine on the holder's side: work started and finished inside its turn, work
finishing after its turn ended through the work's own frames, a bridge call of the work attributed to it, an event of
a work closed since refused by the platform, a result past the engine's bound carrying its ``result_path``, and work
still open when the engine ends lost with the engine."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.session_driving import close, event, events_named, state
from tai42_e2e.stack import TaiStack

from ._claude_support import engine_home, kind_events, played, playing, sent_turn, steps, turn_ended, written_down

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_WORK = "task-1"
_STARTED = {"event": "background.started", "data": {"work_id": _WORK, "label": "Review the change"}}


def _finished(result: str, *, of_work: bool, **data: Any) -> dict[str, Any]:
    finished = {"work_id": _WORK, "ok": True, "result": result, **data}
    return {"event": "background.finished", "data": finished, **({"work_id": _WORK} if of_work else {})}


async def test_work_started_and_finished_inside_its_turn_is_the_turn_s(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await played(api, session_id, [_STARTED, _finished("reviewed", of_work=False)])

    events = await kind_events(api, session_id, number)
    assert events[:2] == [
        ("background.started", {"work_id": _WORK, "label": "Review the change"}),
        ("background.finished", {"work_id": _WORK, "ok": True, "result": "reviewed", "result_path": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_work_finishing_after_its_turn_is_written_under_the_turn_that_started_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    progress = {"event": "message.final", "data": {"text": "half way"}, "work_id": _WORK}
    number = await sent_turn(api, session_id, steps([_STARTED], after=[progress, _finished("reviewed", of_work=True)]))
    await turn_ended(api, session_id, number)

    finished = await event(api, session_id, "background.finished")
    assert (finished["turn"], finished["work_id"]) == (number, _WORK)
    assert finished["data"]["result"] == "reviewed"
    (final,) = [frame for frame in await events_named(api, session_id, "message.final") if frame.get("work_id")]
    assert (final["turn"], final["data"]["text"]) == (number, "half way")
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_bridge_call_of_work_after_its_turn_runs_under_the_turn_that_started_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True, tools=["e2e_echo"])
    call = {"call": "e2e_echo", "arguments": {"payload": "from the work"}, "work_id": _WORK}
    number = await sent_turn(api, session_id, steps([_STARTED], after=[call, _finished("reviewed", of_work=True)]))
    await turn_ended(api, session_id, number)

    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert ended["call"]["ok"] is True
    (made,) = await events_named(api, session_id, "bridge.call")
    assert (made["turn"], made["work_id"], made["data"]["call_id"]) == (number, _WORK, ended["call"]["call_id"])
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["turn"], result["work_id"], result["data"]["ok"]) == (number, _WORK, True)
    await event(api, session_id, "background.finished")
    await close(api, session_id)


async def test_an_event_of_work_closed_since_is_refused_by_the_platform_at_turn_0(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    late = {"event": "message.final", "data": {"text": "too late"}, "work_id": _WORK}
    number = await sent_turn(api, session_id, steps([_STARTED], after=[_finished("reviewed", of_work=True), late]))
    await turn_ended(api, session_id, number)

    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (0, {"code": "no_work", "message": f"work {_WORK} is not open"})
    assert [frame["turn"] for frame in await events_named(api, session_id, "background.finished")] == [number]
    assert not [frame for frame in await events_named(api, session_id, "message.final") if frame.get("work_id")]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_result_past_the_engine_s_bound_carries_the_path_of_the_whole(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    path = ".tai42/background/task-1.txt"
    number = await played(api, session_id, [_STARTED, _finished("the head of it", of_work=False, result_path=path)])

    (finished,) = await events_named(api, session_id, "background.finished")
    assert finished["turn"] == number
    assert (finished["data"]["result"], finished["data"]["result_path"]) == ("the head of it", path)
    await close(api, session_id)


async def test_work_open_when_the_engine_ends_is_lost_with_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await sent_turn(api, session_id, steps([_STARTED], after=[{"exit": 1}]))
    await turn_ended(api, session_id, number)

    lost = await event(api, session_id, "background.lost")
    assert (lost["turn"], lost["data"]) == (number, {"work_id": _WORK, "cause": "engine gone"})
    assert "background.finished" not in [name for name, _ in await kind_events(api, session_id, number)]
    await state(api, session_id, "idle")
    await close(api, session_id)
