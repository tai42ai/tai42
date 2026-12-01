"""The worker-local cache of live sandbox-session handles, keyed by session id.

It caches handles, never facts: the session's holder reads the ledger row's ``state`` before a
handle is used, and a row that is not ``running`` drops the handle and takes the wake path.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from tai42_contract.sandbox import SandboxSession

#: How the holder reads a session's ledger row: its ``state``, or ``None`` where no row is.
LedgerState = Callable[[str], Awaitable[str | None]]

_HANDLES: Final[dict[str, SandboxSession]] = {}


async def live_handle(session_id: str, sandbox_session_id: str, ledger_state: LedgerState) -> SandboxSession | None:
    """The cached handle of ``session_id`` while its ledger row is ``running``; ``None`` (handle dropped) otherwise."""
    state = await ledger_state(sandbox_session_id)
    if state != "running":
        _HANDLES.pop(session_id, None)
        return None
    handle = _HANDLES.get(session_id)
    if handle is not None and handle.id != sandbox_session_id:
        _HANDLES.pop(session_id, None)
        return None
    return handle


def keep_handle(session_id: str, handle: SandboxSession) -> None:
    """Cache ``handle`` as ``session_id``'s live handle."""
    _HANDLES[session_id] = handle


def drop_handle(session_id: str) -> None:
    """Drop ``session_id``'s cached handle, if any."""
    _HANDLES.pop(session_id, None)


__all__ = ["LedgerState", "drop_handle", "keep_handle", "live_handle"]
