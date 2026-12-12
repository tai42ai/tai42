"""The builtin session read: a run reads the turn an input it sent started.

``session_wait`` reads the state of the turn an input started — the input sent through ``session_input``, the
tool face of the input route's operation. A run answers the asks the read hands it through ``interaction_answer``.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app

from tai42_skeleton.operations.errors import refusals_as_tool_errors
from tai42_skeleton.operations.sessions.turn_wait import wait_for_input_turn


@tai42_app.tools.tool(tags={"sessions"}, tier="read")
async def session_wait(session_id: str, input_id: str) -> dict[str, Any]:
    """Wait for the state of the turn an input started: its end, or the oldest question it waits on you to answer.

    Args:
        session_id: The session the input was sent to.
        input_id: The input, as ``session_input`` answered it.

    Returns:
        ``{turn, stopped, cause?, message?, usage}`` where the turn ended (``message`` its final text, absent
        where it wrote none), or ``{turn, ask}`` where it waits on a question: answer it with
        ``interaction_answer`` and wait again. A question the person completes at a link is waited through.
    """
    with refusals_as_tool_errors():
        return await wait_for_input_turn(session_id, input_id)
