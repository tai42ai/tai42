"""The one sandbox session of a workspace key, brought up where it is not."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxSession, SandboxSessionSpec, SandboxWorkspaceHeldError

from tai42_skeleton.connectors.command_server.offer import refuse_start_where_not_offered

# Between two reads of a session another caller is creating or waking.
_POLL_SECONDS: Final = 0.2


async def awake_session(workspace_key: str, spec: Callable[[], Awaitable[SandboxSessionSpec]]) -> SandboxSession:
    """The session of ``workspace_key`` a server is started in, its compute up and its idle time started anew.

    Refused where the deployment offers no command server now.
    ``spec`` is asked for only where the session is created or woken, so what it refuses never reaches
    a session already awake. One being created or woken by another caller is waited for, with no bound
    of its own.
    """
    await refuse_start_where_not_offered()
    sandbox = tai42_app.sandboxes.require_sandbox()
    while True:
        info = next((row for row in await sandbox.list_sessions() if row.workspace_key == workspace_key), None)
        if info is not None and info.state == "running":
            session = await sandbox.get_session(info.id)
            await session.touch()
            return session
        if info is None or info.state == "asleep":
            try:
                return await sandbox.create_session(await spec())
            except SandboxWorkspaceHeldError:
                # Another caller took the key since the read: its session is the one to use.
                continue
        await asyncio.sleep(_POLL_SECONDS)
