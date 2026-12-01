"""A sender's hold attempt after its command: the holder on this worker, or ``None`` where another holds it."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def try_hold(session_id: str) -> Holder | None:
    """Take the session's hold and run its holder here, where nobody holds it."""
    # Imported at call time: the actor reads the kind registry and the template store of this package.
    from tai42_skeleton.sessions.actor.workers import hold_and_serve

    return await hold_and_serve(session_id)


__all__ = ["try_hold"]
