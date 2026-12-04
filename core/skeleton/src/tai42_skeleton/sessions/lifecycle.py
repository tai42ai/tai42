"""Sessions lifecycle hooks, registered by the app at construction whatever routers it mounts."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_HIDDEN

from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.sessions.answer_continuation import session_answer


async def register_session_answer_tool() -> None:
    """Force-register the hidden ``session_answer`` continuation every session ask is stored toward.

    A mandatory mechanism, never an operator-excludable catalog tool nor one offered to a model; registered in every
    epoch build, so every session ask's continuation resolves.
    """
    tai42_app.tools.tool(
        session_answer, name=SESSION_ANSWER_TOOL, tags={"sessions"}, meta={TOOL_META_HIDDEN: True}, force=True
    )


__all__ = ["register_session_answer_tool"]
