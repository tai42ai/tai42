"""The best-effort emit every platform event shares.

A platform event states a fact the platform already holds; a deployment acts on it through a hook on
its topic. The emit never changes the outcome it announces: a hooks-manager fault is logged at
WARNING and the caller carries on.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_skeleton.hooks import cache as hooks_cache

logger = logging.getLogger(__name__)

__all__ = ["emit_platform_event"]


async def emit_platform_event(topic: str, payload: dict[str, Any], *, failure_desc: str) -> None:
    """Emit ``topic`` with ``payload`` on the hooks manager, best-effort.

    A hooks-manager fault is logged at WARNING as ``failed to emit <topic> <failure_desc>`` and
    never reaches the caller.
    """
    try:
        await hooks_cache.get_hooks_manager().on_event(topic=topic, payload=payload)
    except Exception:
        logger.warning("failed to emit %r %s", topic, failure_desc, exc_info=True)
