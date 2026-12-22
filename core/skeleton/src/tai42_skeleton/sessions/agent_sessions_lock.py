"""The lock a template's open-sessions count and a session's insert of it share, one per template."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.lock_keys import AGENT_SESSIONS_LOCK_NAMESPACE
from tai42_skeleton.db.locks import advisory_name_lock


@asynccontextmanager
async def agent_sessions_lock(agent: str) -> AsyncIterator[None]:
    """Hold template ``agent``'s lock for the body: an open's read and insert, or a rename's or delete's count and act.

    Each runs whole before another starts, so a template is never renamed or deleted with an open session.
    """
    async with advisory_name_lock(SKELETON_COMPONENT, AGENT_SESSIONS_LOCK_NAMESPACE, agent):
        yield


__all__ = ["agent_sessions_lock"]
