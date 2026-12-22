"""The scripted engine's state of a session, kept in the session's workspace so it outlives the worker that ran it.

An engine runs beside the platform's worker: the frames of a turn it has not seen acknowledged, the event it raised
and has not run to its end, and the turn's own ask it still waits on stay with it when the worker is lost, and it
presents them again to the next holder's kind. The scripted engine keeps that state in the workspace, ends its own
worker at the point its script names — once per session —, and writes what each ``attach`` was handed, and where its
script says each start, placement, fork and shutdown of its engine and each ask end it read, where the files door
reads it. Whether the engine is up — started and neither shut down nor ended since — is kept there too, so an ``attach``
answers the state its script names only for an engine that runs.
It counts the calls of each step its script fails there too, so the count goes on across workers.
"""

from __future__ import annotations

import os
import signal
from typing import Any, Literal, NoReturn

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.agent_kinds import Acknowledged
from tai42_contract.sandbox import SandboxFileNotFoundError
from tai42_contract.sandbox.base import SessionSandbox

#: The workspace file the engine's state lives in.
STATE_FILE = ".engine-state.json"

#: The workspace file the engine's starts, placements, forks, shutdowns and the ask ends it read are written to, one
#: per line, in order.
ENGINE_ACTS_FILE = ".engine-acts"

#: An act of the engine the script records.
EngineAct = Literal["start", "place", "fork", "shutdown", "answer"]

#: The workspace file counting the calls of each step the script fails, by the step's name.
STEP_CALLS_FILE = ".step-calls.json"

#: The workspace file holding what the newest ``attach`` was handed.
ATTACHED_FILE = ".attached.json"

#: The workspace file holding whether the engine is up: ``up`` or ``down``.
ENGINE_UP_FILE = ".engine-up"

#: Where a script ends the engine's worker: after the frame of that event was written, after ``open_turn``
#: wrote its turn's ``turn.started`` (``turn.started``), after it wrote its ``engine_turn`` command and
#: before the holder took it (``engine_turn``), inside the engine's shutdown (``shutdown``), in a fork's
#: ``kind.fork`` before it acts (``fork``) or after it acted (``forked``), once a step's ``rt.fail`` wrote its ``fail``
#: and before the holder executed it (``fail_written``), once the holder executed that ``fail`` and the record
#: reads ``failed`` (``failed``), or as the holder hands the engine an ask's end, before the engine reads it
#: (``answer``).
LossPoint = Literal[
    "background.finished",
    "message.final",
    "usage",
    "turn.started",
    "engine_turn",
    "shutdown",
    "fork",
    "forked",
    "fail_written",
    "failed",
    "answer",
]

#: The frames a turn presents.
FrameEvent = Literal[
    "background.started",
    "background.finished",
    "message.delta",
    "reasoning.delta",
    "message.final",
    "tool.call",
    "tool.result",
    "usage",
]


class EngineFrame(BaseModel):
    """One frame of a turn: its event, its id, and what it carries."""

    model_config = ConfigDict(extra="forbid")

    event: FrameEvent
    frame_id: str
    text: str = ""
    work_id: str | None = None
    call_id: str | None = None
    result_path: str | None = None
    tokens: int = 0


class EngineEvent(BaseModel):
    """An event the engine raised as a turn of its own: its frame and its vendor kind."""

    model_config = ConfigDict(extra="forbid")

    frame_id: str
    kind: str


class AskBesideCall(BaseModel):
    """A turn's own ask still waited on, and the bridge call the turn made while it waits."""

    model_config = ConfigDict(extra="forbid")

    ask_id: str
    call_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict[str, Any])


class SessionEngineState(BaseModel):
    """Whether the engine already lost its worker once, the turn frames it holds, its unfinished event, and the turn's
    own ask it waits on beside a bridge call."""

    model_config = ConfigDict(extra="forbid")

    worker_lost: bool = False
    frames: list[EngineFrame] = Field(default_factory=list[EngineFrame])
    event: EngineEvent | None = None
    asking: AskBesideCall | None = None


class StepCalls(BaseModel):
    """The calls of each step the script fails, made so far in the session's workspace."""

    model_config = ConfigDict(extra="forbid")

    calls: dict[str, int] = Field(default_factory=dict[str, int])


async def read_engine_state(sandbox: SessionSandbox) -> SessionEngineState:
    """The engine's state of the session; a fresh one where the engine kept none."""
    try:
        return SessionEngineState.model_validate_json(await sandbox.get_file(STATE_FILE))
    except SandboxFileNotFoundError:
        return SessionEngineState()


async def write_engine_state(sandbox: SessionSandbox, state: SessionEngineState) -> None:
    await sandbox.put_file(STATE_FILE, state.model_dump_json().encode())


async def record_attach(sandbox: SessionSandbox, acknowledged: Acknowledged) -> None:
    await sandbox.put_file(ATTACHED_FILE, acknowledged.model_dump_json().encode())


async def mark_engine_up(sandbox: SessionSandbox, up: bool) -> None:
    await sandbox.put_file(ENGINE_UP_FILE, b"up" if up else b"down")


async def engine_is_up(sandbox: SessionSandbox) -> bool:
    """Whether the engine is up; an engine never started is not."""
    try:
        return await sandbox.get_file(ENGINE_UP_FILE) == b"up"
    except SandboxFileNotFoundError:
        return False


async def record_engine_act(sandbox: SessionSandbox, act: EngineAct) -> None:
    """Append ``act`` to the engine's acts in the workspace."""
    try:
        acts = (await sandbox.get_file(ENGINE_ACTS_FILE)).decode()
    except SandboxFileNotFoundError:
        acts = ""
    await sandbox.put_file(ENGINE_ACTS_FILE, f"{acts}{act}\n".encode())


async def count_step_call(sandbox: SessionSandbox, step: str) -> int:
    """Count one call of ``step`` in the workspace; its number, from 1.

    A fork's workspace is its source's, so a fork's count goes on from its source's."""
    try:
        counts = StepCalls.model_validate_json(await sandbox.get_file(STEP_CALLS_FILE))
    except SandboxFileNotFoundError:
        counts = StepCalls()
    number = counts.calls.get(step, 0) + 1
    counts.calls[step] = number
    await sandbox.put_file(STEP_CALLS_FILE, counts.model_dump_json().encode())
    return number


def unacknowledged(frames: list[EngineFrame], acknowledged_frame: str | None) -> list[EngineFrame]:
    """The frames after the one the log acknowledged; every frame where it acknowledged none of them."""
    ids = [frame.frame_id for frame in frames]
    if acknowledged_frame not in ids:
        return frames
    return frames[ids.index(acknowledged_frame) + 1 :]


async def lose_worker(sandbox: SessionSandbox, state: SessionEngineState) -> NoReturn:
    """End the worker the engine runs under at once, as a lost machine does; recorded so it happens once."""
    state.worker_lost = True
    await write_engine_state(sandbox, state)
    os.killpg(os.getpgid(0), signal.SIGKILL)
    raise SystemExit(f"the worker's process group survived its SIGKILL: {os.getpgid(0)}")


__all__ = [
    "ATTACHED_FILE",
    "ENGINE_ACTS_FILE",
    "ENGINE_UP_FILE",
    "STATE_FILE",
    "STEP_CALLS_FILE",
    "AskBesideCall",
    "EngineAct",
    "EngineEvent",
    "EngineFrame",
    "FrameEvent",
    "LossPoint",
    "SessionEngineState",
    "StepCalls",
    "count_step_call",
    "engine_is_up",
    "lose_worker",
    "mark_engine_up",
    "read_engine_state",
    "record_attach",
    "record_engine_act",
    "unacknowledged",
    "write_engine_state",
]
