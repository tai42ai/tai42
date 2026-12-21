"""The fork: a new session of the same template opened through the open seam from a point of one of the caller's.

The new record carries this session's template, version and ``keep_running``, the tier computed as
an open's from the forking principal's network reach now, the forking principal's disk class now, and
``forked_from``; it is inserted with this session's ``fork`` command in one write, and this session's
holder runs its open.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.errors import UnavailableError
from tai42_contract.sessions import ForkedFrom

from tai42_skeleton.operations import BadRequestError, ConflictError, LimitReachedError, NotFoundError, operation
from tai42_skeleton.operations.limits import effective_limits
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.sessions import SessionView
from tai42_skeleton.operations.sessions.session_acts import refuse_busy, refuse_turn_point
from tai42_skeleton.operations.sessions.session_open import (
    insert_counted,
    kind_declarations,
    network_tier,
    opened_template,
)
from tai42_skeleton.operations.sessions.session_views import caller, not_yours, reached_session, session_view
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.agent_sessions_lock import agent_sessions_lock
from tai42_skeleton.sessions.ended import fork_refusal
from tai42_skeleton.sessions.store import read_record


class SessionFork(BaseModel):
    """The fork's body: the turn its point is before, or none for the conversation as it stands."""

    model_config = ConfigDict(extra="forbid")

    turn: int | None = Field(default=None, ge=1)


@operation(
    summary="Fork a session",
    tags=["sessions"],
    errors=[BadRequestError, NotFoundError, ConflictError, LimitReachedError, UnavailableError, *USE_ERRORS],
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
    async with agent_sessions_lock(source.agent):
        template = await opened_template(source.agent, source.agent_version)
        lifetime = kind_declarations(template)
        limits = await effective_limits(caller())
        forked_id = await insert_counted(
            limits=limits,
            template=template,
            keep_running=source.keep_running,
            network=network_tier(template, limits.values.network_reach),
            state_lifetime=lifetime,
            forked_from=ForkedFrom(session=session_id, turn=turn),
        )
    await hold_and_serve(session_id)
    record = await read_record(forked_id)
    if record is None:
        raise not_yours(forked_id)
    return await session_view(record)


__all__ = ["SessionFork", "fork_session"]
