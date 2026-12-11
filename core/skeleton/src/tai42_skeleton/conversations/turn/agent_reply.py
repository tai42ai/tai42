"""An agent run's value mapped to the turn's outcome — one mapping for every door an agent terminal arrives through.

The live start, the live resume and the detached completion of an agent turn read the same run
value and map it through the same rules: :func:`agent_terminal_outcome` reduces whatever it is
given (:func:`agent_run_value`) before it maps, so the check a door declares over the run's result
(:func:`~tai42_skeleton.conversations.turn.outcome.outcome_check` of :func:`agent_terminal_outcome`)
refuses exactly what the turn then fails on, whichever door hands it the value, and the reply it
produces is the one the check accepted.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.agent.events import (
    MessageFinal,
    RecursionLimitFinal,
    StructuredFinal,
    StructuredOutputUnresolvedFinal,
)
from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _ResolvedOutcome,
    _serialize_structured,
    _SilentOutcome,
    _text_part,
    _tool_error,
)
from tai42_skeleton.conversations.turn.tool_turn import mapped_reply
from tai42_skeleton.tools.run_value import serialize_tool_result

__all__ = ["EMPTY_ANSWER_ERROR", "NO_TERMINAL_VALUE", "agent_run_value", "agent_terminal_outcome"]

# The failure text of an agent run that finished with no answer to deliver.
EMPTY_ANSWER_ERROR = "agent produced an empty answer"

# The value of an agent run whose drive ended with no terminal event, as the agent's drain returns it.
NO_TERMINAL_VALUE = ""


def agent_run_value(terminal: Any) -> Any:
    """The drive's terminal as the value a run of the agent's tool returns on every other door.

    A door binding's updates, the door's result check and the turn's reply all read it, so ``.`` is
    the same whichever door ran the agent — live here, or a parked run's resumed terminal, which
    ``run_tool`` reduced: the run's value (a message final → its text; a structured final → its
    data; a typed non-fatal outcome as it is) goes through the same tool-result reduction
    :func:`serialize_tool_result`, so a null answer stays null. Any other value — a park, or a
    value already reduced — passes through, so the reduction applied twice gives the value it gave
    once. A drive with no terminal has no terminal to reduce: its value is :data:`NO_TERMINAL_VALUE`.
    """
    if isinstance(terminal, MessageFinal):
        value: Any = terminal.text
    elif isinstance(terminal, StructuredFinal):
        value = terminal.data
    elif isinstance(terminal, StructuredOutputUnresolvedFinal | RecursionLimitFinal):
        value = terminal
    else:
        return terminal
    return serialize_tool_result(value)


async def agent_terminal_outcome(
    route: ConversationRoute,
    value: Any,
    *,
    turn: dict[str, object] | None,
    parked: list[dict[str, Any]],
) -> _SilentOutcome | _ResolvedOutcome | _FailedOutcome:
    """Map a finished agent run's ``value``, reduced by :func:`agent_run_value`, to the turn's outcome.

    With no ``reply_expr`` the value is the answer text (a non-string serialized to one string); a
    null or blank answer is the client-safe :data:`EMPTY_ANSWER_ERROR`. With a ``reply_expr`` the value is
    the ``.`` mapped through it (:func:`~tai42_skeleton.conversations.turn.tool_turn.mapped_reply`):
    a null/blank reply is a designed silent outcome and a reply the route cannot map is the turn's
    error outcome.
    """
    value = agent_run_value(value)
    if route.reply_expr is None:
        text = "" if value is None else _serialize_structured(value)
        if not text.strip():
            return _tool_error(EMPTY_ANSWER_ERROR)
        return _ResolvedOutcome(parts=[_text_part(text)])
    return await mapped_reply(route, value, turn=turn, asks=[], parked=parked)
