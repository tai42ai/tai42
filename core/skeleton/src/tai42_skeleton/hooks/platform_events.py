"""The best-effort emit every platform event shares.

A platform event states a fact the platform already holds; a deployment acts on it through a hook on
its topic. The emit never changes the outcome it announces: a hooks-manager fault is logged at
WARNING and the caller carries on.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_skeleton.hooks.manager_reach import hooks_manager
from tai42_skeleton.hooks.runs.models import OwnedRecordName

logger = logging.getLogger(__name__)

__all__ = ["emit_platform_event"]


async def emit_platform_event(
    topic: str, payload: dict[str, Any], *, failure_desc: str, about: OwnedRecordName | None = None
) -> None:
    """Emit ``topic`` with ``payload`` on the hooks manager, best-effort.

    A hooks-manager fault is logged at WARNING as ``failed to emit <topic> <failure_desc>`` and
    never reaches the caller. An event ``about`` an owned record fires only the hooks whose owner
    reads it, at the fire.
    """
    try:
        await hooks_manager().on_event(topic=topic, payload=payload, about=about)
    except Exception:
        logger.warning("failed to emit %r %s", topic, failure_desc, exc_info=True)
