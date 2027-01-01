"""A turn's bind — the door, the bound identity and the tool reach its acts run under — and the session's own identity.

An input's turn is bound as its input's key, else the owner's account; an engine-originated turn,
and the open, as the session's own identity (the record's ``key``, else the owner). The bind is
made at the turn's start and kept while this hold lasts; a work of an earlier turn, or a turn taken
over from a lost holder, has its bind rebuilt from the log's facts, its reach computed under it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SessionRecord
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.authz.execution import rebuild_door_identity
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor.held import TurnBind
from tai42_skeleton.sessions.engine_door import ENGINE_DOOR
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.tool_reach import compute_tool_reach

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def bound_session_identity(record: SessionRecord) -> Any:
    """The session's own identity: its ``key`` rebuilt, else its owner's account.

    Raises :class:`IdentityBindError` for the ``engine`` door, naming the cause, where it cannot be rebuilt.
    """
    return await rebuild_door_identity(record.key or record.owner, door=ENGINE_DOOR.name)


@contextmanager
def refused_where_unbound() -> Iterator[None]:
    """An :class:`IdentityBindError` of the body raised as the act's refusal, an :class:`ActRefusedError`."""
    try:
        yield
    except IdentityBindError as refusal:
        raise ActRefusedError(str(refusal)) from refusal


def agent_gone(name: str) -> str:
    """What the agent ``name`` of a session reads as once it is deleted."""
    return held_name_gone(AGENT_TEMPLATE_KIND.noun.one, name)


async def bind_turn(holder: Holder, number: int, *, door: str, identity: Any) -> TurnBind:
    """Bind turn ``number`` as ``identity`` under ``door``, its reach computed now; kept while this hold lasts."""
    held = holder.held
    reach = await compute_tool_reach(held.template, identity)
    bind = TurnBind(door=door, identity=identity, reach=reach, retry=held.template.retry)
    held.turn_binds[number] = bind
    return bind


async def turn_bind(holder: Holder, number: int) -> TurnBind:
    """Turn ``number``'s bind: the one this hold made, else rebuilt from its input or as the session's own.

    Where its identity cannot be rebuilt, raises :class:`ActRefusedError` with the bind's text for the turn's door;
    where the session's agent is deleted, with a held name's words.
    """
    held = holder.held
    kept = held.turn_binds.get(number)
    if kept is not None:
        return kept
    row = await input_of_turn(held.session_id, number)
    with refused_where_unbound():
        if row is None:
            door, identity = ENGINE_DOOR.name, await bound_session_identity(held.record)
        else:
            door, identity = row.door, await rebuild_door_identity(row.key or held.record.owner, door=row.door)
    try:
        return await bind_turn(holder, number, door=door, identity=identity)
    except RecordOutOfReachError as gone:
        raise ActRefusedError(agent_gone(held.template.name)) from gone


__all__ = [
    "TurnBind",
    "agent_gone",
    "bind_turn",
    "bound_session_identity",
    "refused_where_unbound",
    "turn_bind",
]
