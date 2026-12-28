"""The ``interactions_reaction_failed`` platform event: a form's reaction program that failed, told once per window.

A reaction may run at every change of a field, so one broken program fails again and again. The first failure of a
program in one way opens a window in the interactions store, and only the process that opened it emits, so every
worker shares the one window.
"""

from __future__ import annotations

import logging
from typing import Final, Literal

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.hooks.platform_events import emit_platform_event
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

logger = logging.getLogger(__name__)

__all__ = [
    "REACTION_FAILED_EVENT_TOPIC",
    "REACTION_FAILED_WINDOW_SECONDS",
    "ReactionFailureKind",
    "tell_reaction_failed",
]

REACTION_FAILED_EVENT_TOPIC: Final = "interactions_reaction_failed"

#: How long further failures of one program in the same way are told no more.
REACTION_FAILED_WINDOW_SECONDS: Final = 600

#: ``failed``: the program raised, or could not be run as its stored identity; ``timed_out``: it passed the
#: reaction deadline; ``invalid_update``: what it returned does not fit the form.
ReactionFailureKind = Literal["failed", "timed_out", "invalid_update"]


async def tell_reaction_failed(
    *, reaction_tool: str, interaction_id: str, trigger: str, failure_kind: ReactionFailureKind
) -> None:
    """Emit the event for a failed reaction, unless ``reaction_tool`` was told of in this way within the window.

    The payload carries no error text: it can repeat what a person typed. Best-effort: a window that cannot be
    opened is logged at WARNING and nothing is emitted, so the failure reaches its door unchanged.
    """
    settings = interactions_settings()
    key = InteractionStore(settings.key_prefix).reaction_failed_key(reaction_tool, failure_kind)
    try:
        async with client_ctx(RedisClient, settings.redis) as r:
            opened = await r.set(key, "1", nx=True, ex=REACTION_FAILED_WINDOW_SECONDS)
    except Exception:
        logger.warning(
            "the failed reaction %r of interaction %s emits no event: its window could not be opened",
            reaction_tool,
            interaction_id,
            exc_info=True,
        )
        return
    if not opened:
        return
    await emit_platform_event(
        REACTION_FAILED_EVENT_TOPIC,
        {
            "reaction_tool": reaction_tool,
            "interaction_id": interaction_id,
            "trigger": trigger,
            "failure_kind": failure_kind,
        },
        failure_desc=f"for the failed reaction {reaction_tool!r} of interaction {interaction_id}",
    )
