"""An engine that plays in each turn what the turn's input text names, and writes down on its home what it was sent
and what its requests came to.

The text is a JSON object: ``turn``, the steps of the input's turn, sent before its ``turn_done``, and ``after``, the
steps once the holder acknowledged that ``turn_done``; a text that is no such object plays no step. A step is one of:

- ``{"event": name, "data": {...}, "work_id"?: id}``: an event of the turn, or of the open work ``work_id``;
- ``{"figures": {"input_tokens", "output_tokens", "cost_usd"}}``: one result's figures;
- ``{"call": name, "arguments": {...}, "work_id"?: id}``, ``{"describe": name}`` and ``{"ask": question,
  "answer_format": format, "options"?: [...], "schema"?: {...}, "work_id"?: id}``: a request of the platform, its end
  written down as one line of ``requests``;
- ``{"interrupted": true}``: the step ends once the holder stopped the turn;
- ``{"engine_turn": kind, "turn"?: [...], "origin_kind"?: kind}``: a turn of the engine's own, its answer written down
  as one line of ``engine-turns``; an opened one plays its steps and ends naming ``origin_kind`` where the step has it;
- ``{"kept": true}``: the secret values of the last ``credentials`` frame kept in Claude Code's store, as a turn
  that read them keeps them, and recorded as placed where the start asked for the store's redaction; the kept file
  written down as one line of ``kept``, its path from the home's parent;
- ``{"fail": code, "message": text}``: the session's failure, outside a turn;
- ``{"fatal": text}``: the engine ends with a ``fatal`` of the text; ``{"exit": status}``: the daemon dies.

Each ``turn`` and ``credentials`` frame is written down as it is read, as one line of ``turns`` and ``credentials``,
each with this life's ``engine_id``; a ``credentials`` line holds the credential files as the frame found them.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import fields
from pathlib import Path
from typing import Any

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.left_on_home import keep_values
from tai42_e2e_fixtures.scripted_engine.start import start_engine
from tai42_e2e_fixtures.scripted_engine.wire import protocol

_CREDENTIALS_FOLDER = "creds"


def _members(frame: Any) -> dict[str, Any]:
    """The members a frame carries, each nested frame as its own members."""
    carried = {field.name: getattr(frame, field.name) for field in fields(frame)}
    return {
        name: _members(value) if hasattr(value, "__dataclass_fields__") else value
        for name, value in carried.items()
        if value is not protocol.ABSENT
    }


def _write_down(engine: ScriptedEngine, record: str, line: dict[str, Any]) -> None:
    with (engine.home / record).open("a", encoding="utf-8") as lines:
        print(json.dumps({"engine_id": engine.engine_id, **line}), file=lines)


def _credential_files(home: Path) -> dict[str, str]:
    folder = home / _CREDENTIALS_FOLDER
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _keep_secrets(engine: ScriptedEngine) -> None:
    """Keep the values the last ``credentials`` frame names secret in a file of the store, and record them placed
    where the start asked for the store's redaction."""
    *_, last = (engine.home / "credentials").read_text(encoding="utf-8").splitlines()
    handed = json.loads(last)
    values = {name: handed["files"][name] for name in handed["frame"]["secret"]}
    kept = keep_values(engine.home, values, redaction_owed=engine.start.scrub_transcript)
    _write_down(engine, "kept", {"path": str(kept.relative_to(engine.home.absolute().parent))})


def _work(step: dict[str, Any]) -> str | protocol.Absent:
    return step.get("work_id", protocol.ABSENT)


async def _request(engine: ScriptedEngine, turn: int, step: dict[str, Any]) -> dict[str, Any]:
    """Make the request ``step`` names, and return its end."""
    if "call" in step:
        result = await engine.call(turn, step["call"], step["arguments"], work_id=_work(step))
        return {"call": _members(result)}
    if "describe" in step:
        return {"describe": _members(await engine.describe(step["describe"]))}
    raised = await engine.ask(
        turn,
        step["ask"],
        answer_format=step["answer_format"],
        options=step.get("options", protocol.ABSENT),
        schema=step.get("schema", protocol.ABSENT),
        work_id=_work(step),
    )
    if raised.ask_id is protocol.ABSENT:
        return {"ask": _members(raised)}
    return {"ask": _members(raised), "end": _members(await engine.answer(raised.ask_id))}


async def _engine_turn(engine: ScriptedEngine, step: dict[str, Any]) -> None:
    opened = await engine.open_turn(step["engine_turn"])
    _write_down(engine, "engine-turns", {"crossed": True} if opened is None else _members(opened))
    if opened is None or opened.turn is protocol.ABSENT:
        return
    await _play(engine, opened.turn, step.get("turn", []))
    await engine.end_turn(opened.turn, origin_kind=step.get("origin_kind", protocol.ABSENT))


async def _play(engine: ScriptedEngine, turn: int, steps: list[dict[str, Any]]) -> None:
    for step in steps:
        if "event" in step:
            engine.send_event(turn, step["event"], step["data"], work_id=_work(step))
        elif "figures" in step:
            engine.send_figures(turn, **step["figures"])
        elif {"call", "describe", "ask"} & step.keys():
            _write_down(engine, "requests", await _request(engine, turn, step))
        elif "interrupted" in step:
            await engine.interrupted(turn)
        elif "engine_turn" in step:
            await _engine_turn(engine, step)
        elif "kept" in step:
            _keep_secrets(engine)
        elif "fail" in step:
            await engine.fail(step["fail"], step["message"])
        elif "fatal" in step:
            raise RuntimeError(step["fatal"])
        elif "exit" in step:
            os._exit(step["exit"])
        else:
            raise ValueError(f"no step of this script: {step}")


def _input_steps(text: str | None) -> dict[str, Any]:
    try:
        named = json.loads(text or "")
    except json.JSONDecodeError:
        return {}
    return named if isinstance(named, dict) else {}


async def _write_down_credentials(engine: ScriptedEngine) -> None:
    while True:
        frame = await engine.next_credentials()
        _write_down(engine, "credentials", {"frame": _members(frame), "files": _credential_files(engine.home)})


async def _play_turns(engine: ScriptedEngine) -> None:
    while True:
        frame = await engine.next_turn()
        _write_down(engine, "turns", {"frame": _members(frame)})
        steps = _input_steps(frame.input.text)
        await _play(engine, frame.turn, steps.get("turn", []))
        await engine.end_turn(frame.turn)
        await _play(engine, frame.turn, steps.get("after", []))


async def play(engine: ScriptedEngine) -> None:
    # The turns' own error ends the engine, its text the ``fatal``'s, so the turns run in this task.
    writing = asyncio.create_task(_write_down_credentials(engine))
    try:
        await _play_turns(engine)
    finally:
        writing.cancel()


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play)))
