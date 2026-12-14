"""A turn's bind — the door, the bound identity and the tool reach its acts run under — and the session's own identity.

An input's turn is bound as its input's key, else the owner's account; an engine-originated turn,
and the open, as the session's own identity (the record's ``key``, else the owner). The bind is
made at the turn's start and kept while this hold lasts; a work of an earlier turn, or a turn taken
over from a lost holder, has its bind rebuilt from the log's facts, its reach computed under it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.sessions import SessionRecord

from tai42_skeleton.authz.execution import IdentityBindError, rebuild_door_identity, rebuild_execution_identity
from tai42_skeleton.sessions.actor.held import TurnBind
from tai42_skeleton.sessions.engine_door import ENGINE_DOOR
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.tool_reach import compute_tool_reach

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


class TurnUnboundError(Exception):
    """The identity a turn's acts run under can no longer be bound."""


async def bound_session_identity(record: SessionRecord) -> Any:
    """The session's own identity: its ``key`` rebuilt, else its owner's account.

    Raises :class:`IdentityBindError` for the ``engine`` door, naming the cause, where it cannot be rebuilt.
    """
    return await rebuild_door_identity(record.key or record.owner, door=ENGINE_DOOR.name)


async def session_identity(record: SessionRecord) -> Any:
    """The session's own identity, as :func:`bound_session_identity` rebuilds it; ``None`` where it cannot be."""
    try:
        return await bound_session_identity(record)
    except IdentityBindError:
        return None


async def bind_turn(holder: Holder, number: int, *, door: str, identity: Any) -> TurnBind:
    """Bind turn ``number`` as ``identity`` under ``door``, its reach computed now; kept while this hold lasts."""
    held = holder.held
    bind = TurnBind(door=door, identity=identity, reach=await compute_tool_reach(held.template.tools, identity))
    held.turn_binds[number] = bind
    return bind


async def turn_bind(holder: Holder, number: int) -> TurnBind:
    """Turn ``number``'s bind: the one this hold made, else rebuilt from its input or as the session's own."""
    held = holder.held
    kept = held.turn_binds.get(number)
    if kept is not None:
        return kept
    row = await input_of_turn(held.session_id, number)
    if row is None:
        door, identity = ENGINE_DOOR.name, await session_identity(held.record)
    else:
        door, identity = row.door, await rebuild_execution_identity(row.key or held.record.owner)
    if identity is None:
        raise TurnUnboundError(f"turn {number} of session {held.session_id} can no longer be bound")
    return await bind_turn(holder, number, door=door, identity=identity)


__all__ = ["TurnBind", "TurnUnboundError", "bind_turn", "bound_session_identity", "session_identity", "turn_bind"]
