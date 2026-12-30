"""The ``signal_working`` builtin: a run shows or stops the working-on-it indicator of its own conversation by hand.

The platform shows the indicator by itself while a run owes its reply; a run that calls nothing changes nothing.

Authorization fence: a plain builtin takes the capability path — no per-call scope check — so its
reach is bounded by manifest exposure (a deployment opts the module in through a ``tools[].module``
row), and it names no conversation: it acts only on the indicator of the run it is called in.
"""

from __future__ import annotations

import logging
from typing import Literal

from tai42_contract.app import tai42_app
from tai42_contract.conversations import ConversationRoute, door_channel

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.route_settings import route_settings
from tai42_skeleton.conversations.run_identity import answered_conversation
from tai42_skeleton.conversations.settings import conversations_settings

logger = logging.getLogger(__name__)


@tai42_app.tools.tool(tags={"conversations"})
async def signal_working(action: Literal["start", "stop"], seconds: float | None = None) -> dict[str, str | float]:
    """Show or stop the "typing" indicator of the current conversation.

    The indicator already shows by itself while a reply is being prepared. Start it again after sending a
    message on the way, which can take it off the screen; stop it once nothing more will be sent.

    Args:
        action: ``start`` shows the indicator from now on, or, while a question to someone is still open, from the
            moment it is answered. ``stop`` takes it off until a later ``start``; a run that parks on a question
            shows it by itself again once it is resumed.
        seconds: How long ``start`` shows it, up to the conversation's own limit; that limit when left out.

    Returns:
        ``{"signal": "shown", "seconds": <the time given>}``, ``{"signal": "hidden"}``, or
        ``{"signal": "none", "why": <the reason>}`` where there is no indicator to show or stop.
    """
    run_id = working_signal.current_run_id()
    answered = None if run_id is None else await _conversation(run_id)
    if run_id is None or answered is None:
        return _none("no conversation")
    route, client_address = answered
    channel = door_channel(route.door)
    if channel is None or working_signal.signal_channel(channel, run_id) is None:
        return _none(f"no working signal on {channel or route.door}")
    if route_settings(route, conversations_settings()).working_signal_max_seconds <= 0:
        return _none("the signal is off")
    if action == "stop":
        working_signal.hide(run_id)
        return {"signal": "hidden"}
    given = working_signal.show(run_id, seconds, route=route, client_address=client_address)
    return {"signal": "shown", "seconds": given}


async def _conversation(run_id: str) -> tuple[ConversationRoute, str] | None:
    """The conversation the run answers; one that cannot be placed is logged and none, the run unaffected."""
    try:
        return await answered_conversation()
    except Exception:
        logger.exception("conversations: placing the conversation of %s for its working signal failed", run_id)
        return None


def _none(why: str) -> dict[str, str | float]:
    return {"signal": "none", "why": why}
