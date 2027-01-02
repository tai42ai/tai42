"""The fork: a new session of the same template opened through the open seam from a point of one of the caller's.

The new record carries this session's template, version and ``keep_running``, and ``forked_from``; it is
opened through the open seam's one door, under the forking principal's settings now, and inserted with
this session's ``fork`` command in one write, and this session's holder runs its open.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import OwnerEndedError
from tai42_contract.sessions import ForkedFrom

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, LimitReachedError, NotFoundError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.sessions import SessionView
from tai42_skeleton.operations.sessions.session_acts import refuse_busy, refuse_turn_point
from tai42_skeleton.operations.sessions.session_open import opened_record
from tai42_skeleton.operations.sessions.session_views import not_yours, reached_session, session_view
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.ended import fork_refusal
from tai42_skeleton.sessions.store import read_record


class SessionFork(BaseModel):
    """The fork's body: the turn its point is before, or none for the conversation as it stands."""

    model_config = ConfigDict(extra="forbid")

    turn: int | None = Field(default=None, ge=1)


@operation(
    summary="Fork a session",
    tags=["sessions"],
    errors=[
        BadRequestError,
        NotFoundError,
        ConflictError,
        LimitReachedError,
        OwnerEndedError,
        UnavailableError,
        *USE_ERRORS,
    ],
    request_model=SessionFork,
    response_model=SessionView,
)
async def fork_session(session_id: str, turn: int | None = None) -> dict[str, Any]:
    """Open a new session from before ``turn`` of this one (its conversation as it stands without one)."""
    source = await reached_session(session_id)
    refusal = fork_refusal(source, datetime.now(UTC))
    if refusal is not None:
        raise ConflictError(refusal)
    refuse_busy(source)
    if turn is not None:
        await refuse_turn_point(session_id, turn)
    forked_id = await opened_record(
        source.agent,
        source.agent_version,
        source.keep_running,
        forked_from=ForkedFrom(session=session_id, turn=turn),
    )
    await hold_and_serve(session_id)
    record = await read_record(forked_id)
    if record is None:
        raise not_yours(forked_id)
    return await session_view(record)


__all__ = ["SessionFork", "fork_session"]
