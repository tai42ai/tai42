"""The turns a ``claude_code`` engine opens of its own, on the holder's side: each opened through the platform under the
origin kind its frame names and answered with its number, one whose kind came only at its end named on its
``turn.ended``, two opened in order, a refused open answered with the refusal's text, the crossings of an
``engine_turn`` and a platform turn's ``turn`` frame, one asked for while a version move shuts its engine down refused
on the new engine, and a turn of the engine's own going on across a take-over."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    close,
    event,
    events_named,
    lose_the_holder,
    opened,
    state,
    template,
    written_commands,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._claude_support import (
    CLAUDE_CODE,
    ENGINE_SCRIPTS,
    engine_home,
    kind_events,
    play,
    played,
    playing,
    sent_turn,
    signed_in,
    steps,
    turn_ended,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ANSWERED = {"event": "message.final", "data": {"text": "answered"}}


def _own_turn(kind: str | None, **step: Any) -> dict[str, Any]:
    return {"engine_turn": kind, "turn": [_ANSWERED], **step}


async def _started(api: ApiClient, session_id: str, turn: int) -> dict[str, Any]:
    (started,) = [frame for frame in await events_named(api, session_id, "turn.started") if frame["turn"] == turn]
    return started


async def _errors_at_turn_0(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    return [frame["data"] for frame in await events_named(api, session_id, "error") if frame["turn"] == 0]


@pytest.mark.parametrize("kind", ["channel", "human", "an-unknown-word", "unattributed"])
async def test_an_engine_s_turn_opens_under_the_kind_its_frame_names_and_its_number_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await played(api, session_id, after=[_own_turn(kind)])

    (opened,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    own = opened["turn"]
    assert own == number + 1
    ended = await turn_ended(api, session_id, own)
    started = await _started(api, session_id, own)
    assert started["data"]["origin"] == {"source": "engine", "kind": kind}
    assert started["frame_id"]
    assert "origin" not in ended["data"]
    assert await kind_events(api, session_id, own) == [
        ("message.final", {"text": "answered", "structured": None}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_engine_s_turn_with_no_kind_at_its_open_is_named_at_its_end(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await played(api, session_id, after=[_own_turn(None, origin_kind="channel")])

    ended = await turn_ended(api, session_id, number + 1)
    assert (await _started(api, session_id, number + 1))["data"]["origin"] == {"source": "engine", "kind": None}
    assert ended["data"]["origin"] == {"source": "engine", "kind": "channel"}
    await close(api, session_id)


async def test_two_turns_of_the_engine_s_own_open_in_order(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    number = await played(api, session_id, after=[_own_turn("channel"), _own_turn("human")])

    first, second = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 2)
    assert (first["turn"], second["turn"]) == (number + 1, number + 2)
    await turn_ended(api, session_id, number + 2)
    assert (await _started(api, session_id, number + 2))["data"]["origin"]["kind"] == "human"
    await close(api, session_id)


async def test_an_engine_s_turn_whose_credential_no_longer_resolves_is_refused_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    asked = {"ask": "Go on?", "answer_format": "text"}
    number = await sent_turn(api, session_id, steps([asked], after=[_own_turn("channel")]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    (connection,) = (await api.get("/api/connections"))["items"]
    await api.delete(f"/api/connections/{connection['connection_id']}")
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "yes"})
    await turn_ended(api, session_id, number)

    (refused,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    (error,) = await _errors_at_turn_0(api, session_id)
    assert error["code"] == "credential_unresolved"
    assert refused["error"] == error["message"]
    assert len(await events_named(api, session_id, "turn.started")) == 1
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_engine_turn_read_while_a_platform_turn_runs_is_refused_and_the_turn_goes_on(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await played(api, session_id, [_own_turn("channel"), _ANSWERED])

    (refused,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    assert refused["error"] == "a turn is running"
    assert await _errors_at_turn_0(api, session_id) == []
    assert [event for event, _ in await kind_events(api, session_id, number)] == ["message.final", "usage"]
    assert len(await events_named(api, session_id, "turn.started")) == 1
    await close(api, session_id)


async def test_a_turn_frame_crossing_an_unanswered_engine_turn_is_its_answer_and_the_open_opens_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """The holder reads the ``engine_turn`` before or after it sent the queued turn's frame, as its reads fall: the
    platform refuses the open at the call, writing nothing, or at its execution, ``turn N ran since the event``."""
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    asked = {"ask": "Go on?", "answer_format": "text"}
    first = await sent_turn(api, session_id, steps([asked], after=[_own_turn("channel")]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    queued = await api.post(f"/api/sessions/{session_id}/input", json={"text": "queued"})
    assert queued["turn"] is None
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "yes"})

    crossing = first + 1
    assert (await turn_ended(api, session_id, crossing))["data"]["stopped"] is False
    (crossed,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    assert crossed == {"engine_id": crossed["engine_id"], "crossed": True}
    _, ran = await written_down(engine_home(claude_agent_stack, session_id), "turns", 2)
    assert (ran["frame"]["turn"], ran["frame"]["input"]["text"]) == (crossing, "queued")
    refusal = {"code": "engine_turn_refused", "message": f"turn {crossing} ran since the event"}
    assert await _errors_at_turn_0(api, session_id) in ([], [refusal])
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.started")] == [first, crossing]
    await close(api, session_id)


@pytest.mark.needs("store:postgres")
async def test_an_engine_s_turn_asked_for_while_a_version_move_shuts_its_engine_down_is_refused_on_the_new_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """The engine asks at its shutdown's start and holds the holder inside ``kind.shutdown`` until the case has seen
    the open's command written, so the holder executes it once the engine it was asked on has ended."""
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / "asks_a_turn_at_its_first_shutdown.py")
    agent = await template(api, uniq, kind=CLAUDE_CODE, keep_running=True)
    session_id = await opened(api, agent)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in two lines.", "keep_running": True}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    home = engine_home(stack, session_id)
    await written_down(home, "asked", 1)

    async def open_written() -> bool:
        return "engine_turn" in written_commands(stack, session_id)

    message = f"session {session_id} never had its engine turn's command written"
    await wait_for_async(open_written, deadline=SESSION_DEADLINE, message=message)
    (home / "released").write_text("released", encoding="utf-8")

    await event(api, session_id, "session.agent_version")
    await event(api, session_id, "error")
    refusal = {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}
    assert await _errors_at_turn_0(api, session_id) == [refusal]
    assert await events_named(api, session_id, "turn.started") == []
    detail = await state(api, session_id, "idle")
    assert (detail["agent_version"], detail["compute"]) == (2, "running")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_an_engine_s_turn_running_at_a_take_over_goes_on_under_the_next_holder_and_ends_once(
    takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(takeover_stack, uniq, keep_running=True)
    asked = {"ask": "Go on?", "answer_format": "text"}
    number = await sent_turn(api, session_id, steps(after=[_own_turn("channel", turn=[asked, _ANSWERED])]))
    raised = await event(api, session_id, "ask")
    own = raised["turn"]
    assert own == number + 1
    lose_the_holder(takeover_stack)
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": "yes"})

    ended = await turn_ended(api, session_id, own, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    started = [frame["turn"] for frame in await events_named(api, session_id, "turn.started")]
    assert started == [number, own]
    assert [frame["turn"] for frame in await events_named(api, session_id, "turn.ended")] == [number, own]
    assert len(await written_down(engine_home(takeover_stack, session_id), "engine-turns", 1)) == 1
    await close(api, session_id)
