"""The builtin session tools: a run drives a session its principal owns, one input and one read at a time.

``session_input`` writes an input through the input seam under the calling run's door and identity, as the input route
does; ``session_wait`` reads the state of the turn that input started. A run answers the asks the read hands it through
``interaction_answer``.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.sessions import SessionInput

from tai42_skeleton.operations.errors import refusals_as_tool_errors
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.turn_wait import wait_for_input_turn


@tai42_app.tools.tool(tags={"sessions"}, tier="write")
async def session_input(session_id: str, input: SessionInput) -> dict[str, Any]:  # noqa: A002 -- the tool's argument name
    """Send an input to a session you own; it starts the session's next turn, or queues behind its work.

    The input records the door of the run that calls this tool. Read the turn it started with
    ``session_wait``; answer an ask that read hands you with ``interaction_answer``, never as an input.

    Args:
        session_id: The session to send to.
        input: The input: its ``text`` and its ``attachments`` (media ids).

    Returns:
        ``{input_id, turn}``: ``turn`` the turn the input started, null where it queued.
    """
    with refusals_as_tool_errors():
        return await deliver_input(session_id, input)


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
