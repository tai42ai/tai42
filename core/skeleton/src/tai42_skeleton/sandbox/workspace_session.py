"""The sandbox session of a workspace key, as the provider's sessions name it."""

from __future__ import annotations

import asyncio
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxSessionInfo

# Between two reads of a session a caller is creating or waking.
_POLL_SECONDS: Final = 0.2


async def settled_session(workspace_key: str) -> SandboxSessionInfo | None:
    """The session of ``workspace_key``, running or asleep; ``None`` where none is.

    One a caller is creating or waking is waited for, with no bound of its own.
    """
    sandbox = tai42_app.sandboxes.require_sandbox()
    while True:
        info = next((info for info in await sandbox.list_sessions() if info.workspace_key == workspace_key), None)
        if info is None or info.state != "creating":
            return info
        await asyncio.sleep(_POLL_SECONDS)


__all__ = ["settled_session"]
