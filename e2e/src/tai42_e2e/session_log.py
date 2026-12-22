"""A session's log as its owner's attach sends it: its frames and events, an event waited for, the fake engine's
refused turn, and a turn's reply and the bridge call it makes, read from it; a turn driven here starts from an input
sent through the session's input door."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.waiting import wait_for, wait_for_async, wait_for_each_async
from tai42_e2e_kinds.host_signals import read_opened


def frames(body: str) -> list[dict[str, Any]]:
    """The frames of an attach's body."""
    return [json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")]


async def events(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The session's log as its owner's attach replays it, read until the stream goes idle or ends."""
    return frames(await api.sse_until_idle(f"/api/sessions/{session_id}/events"))


async def logged_until[T](
    api: ApiClient,
    session_id: str,
    wanted: Callable[[list[dict[str, Any]]], T | None],
    *,
    deadline: float = SESSION_DEADLINE,
    message: str,
) -> T:
    """The first answer other than ``None`` ``wanted`` gives on the session's log as its owner's attach sends it,
    judged at each frame on the frames sent so far, waited for up to ``deadline`` seconds."""
    logged: list[dict[str, Any]] = []

    def judged(frame: dict[str, Any]) -> T | None:
        logged.append(frame)
        return wanted(logged)

    return await wait_for_each_async(
        api.sse_data(f"/api/sessions/{session_id}/events"), judged, deadline=deadline, message=message
    )


async def event_names(api: ApiClient, session_id: str) -> list[str]:
    """The name of each event of the session's log, in order."""
    return [frame["event"] for frame in await events(api, session_id)]


async def events_named(api: ApiClient, session_id: str, name: str) -> list[dict[str, Any]]:
    """Each frame of the session's log named ``name``, in order."""
    return [frame for frame in await events(api, session_id) if frame["event"] == name]


def engine_turns(logged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``turn.started`` frames of ``logged`` whose turn the engine opened."""
    return [
        frame
        for frame in logged
        if frame["event"] == "turn.started" and frame["data"].get("origin", {}).get("source") == "engine"
    ]


async def input_ids(api: ApiClient, session_id: str, count: int) -> dict[str, str]:
    """Each logged input's id by its text, once ``count`` are logged."""

    def received(logged: list[dict[str, Any]]) -> dict[str, str] | None:
        echoes = [frame for frame in logged if frame["event"] == "input.received"]
        return {frame["data"]["text"]: frame["data"]["input_id"] for frame in echoes} if len(echoes) >= count else None

    return await logged_until(api, session_id, received, message=f"{count} inputs never reached {session_id}")


async def engine_turn_final(api: ApiClient, session_id: str) -> dict[str, Any]:
    """The ``message.final`` of the session's first engine-originated turn, once it is logged."""

    def final(logged: list[dict[str, Any]]) -> dict[str, Any] | None:
        opened_by_engine = {frame["turn"] for frame in engine_turns(logged)}
        finals = [frame for frame in logged if frame["event"] == "message.final" and frame["turn"] in opened_by_engine]
        return finals[0] if finals else None

    return await logged_until(api, session_id, final, message=f"{session_id} logged no engine turn's final")


async def event(
    api: ApiClient, session_id: str, name: str, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``count``-th event ``name`` of the session's log, waited for up to ``deadline`` seconds."""

    def nth(logged: list[dict[str, Any]]) -> dict[str, Any] | None:
        named = [frame for frame in logged if frame["event"] == name]
        return named[count - 1] if len(named) >= count else None

    return await logged_until(
        api, session_id, nth, deadline=deadline, message=f"session {session_id} never logged {name}"
    )


async def event_after_close(
    api: ApiClient, session_id: str, name: str, *, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The first event ``name`` of the session's log, read by replaying the log until it holds one, up to ``deadline``
    seconds: an attach to a closed session replays its log and ends, so an event its holder logs after its close is
    never seen live."""

    async def logged() -> dict[str, Any] | None:
        return next(iter(await events_named(api, session_id, name)), None)

    return await wait_for_async(logged, deadline=deadline, message=f"session {session_id} never logged {name}")


async def final_text(api: ApiClient, session_id: str, turn: int) -> str:
    """The text of turn ``turn``'s ``message.final``."""
    (final,) = [frame for frame in await events_named(api, session_id, "message.final") if frame["turn"] == turn]
    return str(final["data"]["text"])


async def engine_turn_refused(api: ApiClient, session_id: str, message: str, signal_dir: Path) -> None:
    """Assert the fake engine's turn refused: its command not applied at turn ``0`` with ``message``, its ``open_turn``
    call (answered to ``signal_dir``) raising it, and no engine-originated ``turn.started``."""
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (0, {"code": "engine_turn_refused", "message": message})
    (opened_turn,) = wait_for(lambda: read_opened(str(signal_dir)), deadline=30.0, message="open_turn never answered")
    assert opened_turn.raised is not None
    assert message in opened_turn.raised
    assert engine_turns(await events(api, session_id)) == []


def _ended_turn_text(logged: list[dict[str, Any]], turn: int) -> str | None:
    """The text of turn ``turn``'s ``message.final`` once ``logged`` holds the turn's ``turn.ended``."""
    if not any(frame["event"] == "turn.ended" and frame["turn"] == turn for frame in logged):
        return None
    (final,) = [frame for frame in logged if frame["event"] == "message.final" and frame["turn"] == turn]
    return str(final["data"]["text"])


async def turn_reply(api: ApiClient, session_id: str, *, count: int = 1, deadline: float = SESSION_DEADLINE) -> str:
    """The final text of the session's ``count``-th turn, its start and its end waited for up to ``deadline``
    seconds."""

    def replied(logged: list[dict[str, Any]]) -> str | None:
        started = [frame for frame in logged if frame["event"] == "turn.started"]
        return _ended_turn_text(logged, started[count - 1]["turn"]) if len(started) >= count else None

    return await logged_until(
        api, session_id, replied, deadline=deadline, message=f"session {session_id} never ended turn {count}"
    )


def _input_turn_number(logged: list[dict[str, Any]], input_id: str) -> int | None:
    """The number of the turn input ``input_id`` started, once ``logged`` holds its ``turn.started``."""
    started = [
        frame["turn"]
        for frame in logged
        if frame["event"] == "turn.started" and frame["data"].get("input_id") == input_id
    ]
    return int(started[0]) if started else None


async def input_turn(api: ApiClient, session_id: str, input_id: str, *, deadline: float = SESSION_DEADLINE) -> int:
    """The number of the turn input ``input_id`` started, its start waited for up to ``deadline`` seconds."""
    return await logged_until(
        api,
        session_id,
        lambda logged: _input_turn_number(logged, input_id),
        deadline=deadline,
        message=f"session {session_id} never started the turn of input {input_id}",
    )


async def input_reply(api: ApiClient, session_id: str, text: str, *, deadline: float = SESSION_DEADLINE) -> str:
    """The final text of the turn the input ``text`` starts, its start and its end waited for up to ``deadline``
    seconds."""
    input_id = (await api.post(f"/api/sessions/{session_id}/input", json={"text": text}))["input_id"]

    def replied(logged: list[dict[str, Any]]) -> str | None:
        number = _input_turn_number(logged, input_id)
        return None if number is None else _ended_turn_text(logged, number)

    return await logged_until(
        api, session_id, replied, deadline=deadline, message=f"session {session_id} never ended the turn of {text!r}"
    )


async def turn_tool_call(api: ApiClient, session_id: str, tool: str, /, **arguments: Any) -> dict[str, Any]:
    """The bridge call of ``tool`` with ``arguments`` the calling session's next turn makes, as its engine reports
    it."""
    return json.loads(await input_reply(api, session_id, json.dumps({"tool": tool, "arguments": arguments})))


__all__ = [
    "engine_turn_final",
    "engine_turn_refused",
    "engine_turns",
    "event",
    "event_after_close",
    "event_names",
    "events",
    "events_named",
    "final_text",
    "frames",
    "input_ids",
    "input_reply",
    "input_turn",
    "logged_until",
    "turn_reply",
    "turn_tool_call",
]
