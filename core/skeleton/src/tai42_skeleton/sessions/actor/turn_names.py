"""The names a turn runs on that are deleted: the session's agent, and each tool its template names."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sessions import AgentTemplate
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.sessions.actor.engine_gone import ENGINE_ENDED_BEFORE_TURN
from tai42_skeleton.sessions.actor.failure import command_unapplied
from tai42_skeleton.sessions.actor.turn_binds import agent_gone
from tai42_skeleton.sessions.template_reach import stored_template_ownership
from tai42_skeleton.sessions.tool_reach import deleted_tools

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.engine_step import EngineStep
    from tai42_skeleton.sessions.actor.held import HeldSession
    from tai42_skeleton.sessions.queue import Command

#: The error code of a turn whose session's agent, or a tool that agent names, is deleted.
HELD_NAME_GONE: Final = "held_name_gone"


async def _deleted_name(template: AgentTemplate) -> str | None:
    """The words of the agent ``template`` is of, or of a tool it names, where that is deleted; else ``None``."""
    try:
        await stored_template_ownership(template.name)
    except RecordOutOfReachError:
        return agent_gone(template.name)
    deleted = await deleted_tools(template.tools)
    return held_name_gone("tool", deleted[0]) if deleted else None


async def held_names_for_turn(
    held: HeldSession, command: Command, step: EngineStep, *, done: bool = True
) -> str | None:
    """Refuse the turn where its agent or a tool that agent names is deleted; the refusal's text, or ``None``.

    The command is left unapplied with its ``error {code: "held_name_gone"}`` — done unless ``done`` is false — and
    the session as it is. It is the ``step``'s ending; a step the kind's report of its engine's end ended is refused
    as an engine that ended before the turn opened.
    """
    gone = await _deleted_name(held.template)
    if gone is None:
        return None
    await step.end(held, command_unapplied(command, held.token, HELD_NAME_GONE, gone, done=done))
    return ENGINE_ENDED_BEFORE_TURN if step.taken_at_engine_end else gone


__all__ = ["HELD_NAME_GONE", "held_names_for_turn"]
