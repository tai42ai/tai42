"""A bridge call holding what Postgres refuses, on a REAL Postgres and Redis: its arguments or its result is left out
of the log and of its turn's row, the tool and the engine get the real ones, and its turn ends.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    SessionRuntime,
)
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import report_dispatch_usage
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until

from tai42_skeleton.sessions.actor.workers import hold_and_serve

from .._nested_values import nested_list
from .conftest import SessionWorld, holder_lost, taken_by_the_next_holder, turn_row

pytestmark = pytest.mark.integration

_TOOL = "unstored_probe"

#: Values the log refuses.
_REFUSED = [
    pytest.param("cut\x00off", id="NUL"),
    pytest.param({"cut\x00off": 1}, id="NUL in a key"),
    pytest.param([float("inf")], id="not finite"),
    pytest.param(nested_list(249), id="too deep"),
]

#: Values the log refuses that no tool answers: a tool's dispatch ends on them with its own error.
_REFUSED_ARGUMENTS = [
    *_REFUSED,
    pytest.param("lone \ud83d", id="surrogate"),
    pytest.param({"lone \ud83d": 1}, id="surrogate in a key"),
]


@dataclass
class _Probe:
    """The probe tool's handles: what it answers, what each run was given, and whether a run waits for ever."""

    answer: Any = "stored"
    given: list[Any] = field(default_factory=list)
    waits: bool = False


@pytest.fixture
async def probe(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Probe]:
    """A tool in every session's reach that answers ``probe.answer`` and costs 0.25."""
    handles = _Probe()

    @tai42_app.tools.tool(force=True)
    async def unstored_probe(payload: Any = None) -> Any:
        """Answer what the test set."""
        handles.given.append(payload)
        if handles.waits:
            await park_until(asyncio.Event())
        report_dispatch_usage(TokenUsage(input_tokens=1, output_tokens=1, cost_usd=0.25))
        return handles.answer

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["unstored_probe"]')
    reset_all_settings()
    try:
        yield handles
    finally:
        tai42_app.tools.remove_tool(_TOOL)


async def _turn_of_a_call(world: SessionWorld, tool: str, arguments: dict[str, Any]) -> str:
    """A session whose first turn made the call ``c-1`` of ``tool`` and ended."""
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", tool, arguments)]
    await world.send(session_id, "call")
    await world.until_event(session_id, "turn.ended")
    return session_id


def _unrecorded(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "cannot be recorded" in record.getMessage()
    ]


@pytest.mark.parametrize("refused", _REFUSED)
async def test_a_result_the_log_refuses_reaches_the_engine_and_is_left_out_of_the_log_and_the_row(
    world: SessionWorld, probe: _Probe, caplog: pytest.LogCaptureFixture, refused: Any
) -> None:
    probe.answer = refused
    session_id = await _turn_of_a_call(world, _TOOL, {})

    (answered,) = world.kind.bridge_results
    assert (answered.ok, answered.result) == (True, refused)
    (result,) = await world.events_named(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": _TOOL, "ok": True, "cost_usd": 0.25}
    assert await world.events_named(session_id, "error") == []
    row = await turn_row(session_id, 1)
    (entry,) = row.calls
    assert (row.outcome, entry["call_id"], entry["ok"], "result" in entry) == ("success", "c-1", True, False)
    assert _unrecorded(caplog) == [f"the result of call 'c-1' of {_TOOL!r} cannot be recorded"]
    await world.released(session_id)


@pytest.mark.parametrize("refused", _REFUSED_ARGUMENTS)
async def test_arguments_the_log_refuses_reach_the_tool_and_are_left_out_of_the_log(
    world: SessionWorld, probe: _Probe, caplog: pytest.LogCaptureFixture, refused: Any
) -> None:
    session_id = await _turn_of_a_call(world, _TOOL, {"payload": refused})

    assert probe.given == [refused]
    (call,) = await world.events_named(session_id, "bridge.call")
    assert call.data == {"call_id": "c-1", "name": _TOOL}
    (result,) = await world.events_named(session_id, "bridge.result")
    assert (result.data["ok"], result.data["result"]) == (True, "stored")
    assert (await turn_row(session_id, 1)).outcome == "success"
    assert f"the arguments of call 'c-1' of {_TOOL!r} cannot be recorded" in _unrecorded(caplog)
    await world.released(session_id)


@pytest.mark.parametrize(
    ("answer", "replayed"),
    [
        pytest.param("cut\x00off", (False, None, "call c-1 ran, and its result could not be stored"), id="unstored"),
        pytest.param(None, (True, None, None), id="null"),
    ],
)
async def test_a_call_presented_again_after_a_reattach_is_answered_from_the_log_and_runs_once(
    world: SessionWorld, probe: _Probe, answer: Any, replayed: tuple[bool, Any, str | None]
) -> None:
    probe.answer = answer
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _TOOL, {})]
    world.kind.hold_turn.clear()
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.result")
    await holder_lost(session_id)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    world.kind.hold_turn.set()
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended")

    again = world.kind.bridge_results[-1]
    assert (again.ok, again.result, again.error) == replayed
    assert probe.given == [None]
    assert (await world.event_names(session_id)).count("bridge.result") == 1


async def test_a_lost_call_whose_arguments_the_log_left_out_is_ended_by_the_next_holder(
    world: SessionWorld, probe: _Probe
) -> None:
    probe.waits = True
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _TOOL, {"payload": "cut\x00off"})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    await holder_lost(session_id)
    await taken_by_the_next_holder(session_id)

    lost = "call c-1 was lost with its worker"
    (result,) = await world.until_event(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": _TOOL, "ok": False, "error": lost}
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert (ended.data["stopped"], ended.data["cause"]) == (True, "worker lost")
    (entry,) = (await turn_row(session_id, 1)).calls
    assert (entry["call_id"], entry["arguments_digest"], entry["error"]) == ("c-1", None, lost)


async def test_a_call_of_a_tool_name_the_log_refuses_is_refused_under_its_stored_name(
    world: SessionWorld, probe: _Probe
) -> None:
    session_id = await _turn_of_a_call(world, "cut\x00off", {})

    (call,) = await world.events_named(session_id, "bridge.call")
    assert call.data == {"call_id": "c-1", "name": "cut\ufffdoff", "arguments": {}}
    refusal = "tool cut\ufffdoff is not in the session's reach"
    (result,) = await world.events_named(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": "cut\ufffdoff", "ok": False, "error": refusal}
    (entry,) = (await turn_row(session_id, 1)).calls
    assert (entry["name"], entry["error"]) == ("cut\ufffdoff", refusal)
    await world.released(session_id)
