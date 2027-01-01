"""The one sandbox session of a workspace key, brought up where it is not."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxSession, SandboxSessionSpec, SandboxWorkspaceHeldError

from tai42_skeleton.connectors.command_server.offer import refuse_start_where_not_offered
from tai42_skeleton.sandbox.workspace_session import settled_session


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
        info = await settled_session(workspace_key)
        if info is not None and info.state == "running":
            session = await sandbox.get_session(info.id)
            await session.touch()
            return session
        try:
            return await sandbox.create_session(await spec())
        except SandboxWorkspaceHeldError:
            # Another caller took the key since the read: its session is the one to use.
            continue
