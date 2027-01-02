"""The session's acts by its doors: list, get, input, stop, close, a version move and a rewind.

A read is served from the record, the log and the ledger; every act that changes the session is a
command its holder executes, refused early at the route where its write-time precondition fails
and checked again at its execution. A route answers when its command is written and its hold
attempt made, with what the record then shows.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.ownership import OwnershipAct
from tai42_contract.sessions import SessionInput, SessionRecord, SessionState

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.sessions import (
    InputAccepted,
    SessionDetail,
    SessionListing,
    SessionView,
    StopAccepted,
)
from tai42_skeleton.operations.sessions.input_seam import InputDoorNotHeldError, deliver_input, ended_refusal
from tai42_skeleton.operations.sessions.session_open import (
    refuse_beyond_calling_session,
    refuse_environment_beyond_reach,
)
from tai42_skeleton.operations.sessions.session_views import (
    caller,
    not_yours,
    reached_session,
    session_usage,
    session_view,
)
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.ended import ended_detail
from tai42_skeleton.sessions.log import open_turn_started
from tai42_skeleton.sessions.open_work import CLOSE_REFUSED, open_work_refusal
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.store import list_records, read_record
from tai42_skeleton.sessions.template_reach import reached_build_sources, reached_template
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.turn_points import turn_point_refusal
from tai42_skeleton.sessions.turn_runs import turn_runs_or_waits
from tai42_skeleton.sessions.writes import session_write


class SessionListQuery(BaseModel):
    """The list's filters: the state as read, and the template."""

    model_config = ConfigDict(extra="forbid")

    state: SessionState | None = None
    agent: str | None = None


class SessionClose(BaseModel):
    """The close's body: ``force`` stops the running turn and ends the open work."""

    model_config = ConfigDict(extra="forbid")

    force: bool = False


class SessionVersionMove(BaseModel):
    """The version move's body: the version to move to, the active one without one."""

    model_config = ConfigDict(extra="forbid")

    version: int | None = Field(default=None, ge=1)


class SessionRewind(BaseModel):
    """The rewind's body: the turn the session resumes from before."""

    model_config = ConfigDict(extra="forbid")

    turn: int = Field(ge=1)


def _now() -> datetime:
    return datetime.now(UTC)


def _refuse_ended(record: SessionRecord) -> None:
    detail = ended_detail(record, _now())
    if detail is not None:
        raise ended_refusal(detail)


def refuse_busy(record: SessionRecord) -> None:
    """Refuse an act while a turn runs or waits."""
    if turn_runs_or_waits(record):
        raise ConflictError("a turn is running")


def _refuse_open_work(record: SessionRecord) -> None:
    refusal = open_work_refusal(record)
    if refusal is not None:
        raise ConflictError(refusal)


def close_refusal(record: SessionRecord, *, force_offered: bool) -> str | None:
    """Why a close without ``force`` is refused — a turn runs or waits, or work is open — else ``None``.

    ``force_offered`` names ``force`` as the way past, for a door that takes it.
    """
    if turn_runs_or_waits(record):
        return "a turn is running; close with force to stop it" if force_offered else "a turn is running"
    return open_work_refusal(record, closing=force_offered)


def close_refused(record: SessionRecord) -> ConflictError | None:
    """The ``409`` of a close without ``force``, typed by its code, ``force`` its way past; ``None`` for none."""
    why = close_refusal(record, force_offered=True)
    return None if why is None else ConflictError(why, extra={"code": CLOSE_REFUSED})


async def close_reached(record: SessionRecord, force: bool) -> dict[str, Any]:
    """Close the session ``record`` the caller reached, its door's refusals made; its holder checks the close again."""
    return await session_view(await _command(record.id, "close", {"force": force}))


async def refuse_turn_point(session_id: str, turn: int) -> None:
    """Refuse a point before ``turn`` the conversation does not hold: ``404`` never run, ``409`` dropped."""
    refusal = await turn_point_refusal(session_id, turn)
    if refusal is not None:
        raise NotFoundError(refusal.text) if refusal.missing else ConflictError(refusal.text)


async def _command(session_id: str, kind: str, payload: dict[str, Any]) -> SessionRecord:
    async with session_write() as write:
        await write.write_command(session_id, kind, payload)
    await hold_and_serve(session_id)
    record = await read_record(session_id)
    if record is None:
        raise not_yours(session_id)
    return record


@operation(summary="List your sessions", tags=["sessions"], query_model=SessionListQuery, response_model=SessionListing)
async def list_sessions(state: SessionState | None = None, agent: str | None = None) -> dict[str, Any]:
    """The caller's sessions, newest first; a restricted key's are the ones it opened."""
    records = await list_records(caller(), key=restricted_identity(), state=state, agent=agent)
    items = list(await asyncio.gather(*(session_view(record) for record in records)))
    return {"items": items, "total": len(items)}


@operation(summary="Get a session", tags=["sessions"], errors=[NotFoundError], response_model=SessionDetail)
async def get_session(session_id: str) -> dict[str, Any]:
    """The session's record, its compute and its usage."""
    record = await reached_session(session_id)
    return {**await session_view(record), "usage": await session_usage(session_id)}


@operation(
    summary="Send an input to a session",
    tool_name="session_input",
    tags=["sessions"],
    errors=[BadRequestError, ConflictError, NotFoundError, InputDoorNotHeldError],
    request_model=SessionInput,
    response_model=InputAccepted,
)
async def send_session_input(session_id: str, text: str | None = None, attachments: list[str] | None = None) -> dict:
    """Write an input on the session: it starts a turn, or queues behind the holder's work."""
    sent = validate_body(SessionInput, {"text": text, "attachments": attachments or []}, "session input")
    return await deliver_input(session_id, sent)


async def running_turn(session_id: str) -> int | None:
    """The turn the log holds open: the newest ``turn.started`` with no ``turn.ended`` after it."""
    started = await open_turn_started(session_id)
    return None if started is None else started.turn


@operation(
    summary="Stop a session's turn",
    tags=["sessions"],
    errors=[ConflictError, NotFoundError],
    response_model=StopAccepted,
)
async def stop_session(session_id: str) -> dict[str, Any]:
    """Stop the turn running or waiting now; the stop names it and can end no other."""
    record = await reached_session(session_id)
    turn = await running_turn(session_id) if turn_runs_or_waits(record) else None
    if turn is None:
        raise ConflictError("no turn is running or waiting")
    await _command(session_id, "stop", {"turn": turn})
    return {"turn": turn}


async def stop_input(session_id: str, input_id: str, superseded_by: str) -> None:
    """Stop the input a route delivered, for its newer message ``superseded_by``: its turn ended, or it dropped.

    The stop names the input, so it ends the turn that input started where it runs or waits, drops the input where it
    is still queued, and does nothing where its turn has ended.
    """
    await _command(session_id, "stop", {"input_id": input_id, "superseded_by": superseded_by})


@operation(
    summary="Close a session",
    tags=["sessions"],
    errors=[ConflictError, NotFoundError],
    request_model=SessionClose,
    response_model=SessionView,
    destructive=True,
)
async def close_session(session_id: str, force: bool = False) -> dict[str, Any]:
    """Close the session; refused while a turn runs or waits or work is open, unless ``force``."""
    record = await reached_session(session_id)
    refusal = None if force else close_refused(record)
    if refusal is not None:
        raise refusal
    return await close_reached(record, force)


@operation(
    summary="Move a session to an agent version",
    tags=["sessions"],
    errors=[ConflictError, NotFoundError, BadRequestError, *USE_ERRORS],
    request_model=SessionVersionMove,
    response_model=SessionView,
)
async def move_session_version(session_id: str, version: int | None = None) -> dict[str, Any]:
    """Move the session to ``version`` of its template (the active one without one).

    Refused while a turn runs or waits or work is open, once the session has ended, and for a version of another kind
    than the session's.
    """
    record = await reached_session(session_id)
    refuse_busy(record)
    _refuse_open_work(record)
    _refuse_ended(record)
    await reached_template(record.agent, OwnershipAct.USE)
    store = agent_template_store()
    if version is None:
        version, _ = await store.active(record.agent)
    known = {stored.version for stored in await store.versions(record.agent)}
    if version not in known:
        raise NotFoundError(f"agent {record.agent} has no version {version}")
    target = await template_at(record.agent, version)
    if target.kind != record.kind:
        raise BadRequestError(
            f"version {version} of agent {record.agent} is of kind {target.kind}; this session runs kind {record.kind}"
        )
    await reached_build_sources(target)
    await refuse_beyond_calling_session(target)
    limits = await effective_limits(caller())
    refuse_environment_beyond_reach(target, limits.values.environment_reach)
    return await session_view(await _command(session_id, "agent_version", {"version": version}))


@operation(
    summary="Rewind a session",
    tags=["sessions"],
    errors=[ConflictError, NotFoundError],
    request_model=SessionRewind,
    response_model=SessionView,
)
async def rewind_session(session_id: str, turn: int) -> dict[str, Any]:
    """Resume the session from before ``turn``.

    Refused while a turn runs or waits or work is open, and once the session has ended.
    """
    record = await reached_session(session_id)
    refuse_busy(record)
    _refuse_open_work(record)
    _refuse_ended(record)
    await refuse_turn_point(session_id, turn)
    return await session_view(await _command(session_id, "rewind", {"turn": turn}))


__all__ = [
    "close_reached",
    "close_refusal",
    "close_refused",
    "close_session",
    "get_session",
    "list_sessions",
    "move_session_version",
    "refuse_busy",
    "refuse_turn_point",
    "rewind_session",
    "running_turn",
    "send_session_input",
    "stop_input",
    "stop_session",
]
