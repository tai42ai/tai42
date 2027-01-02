"""The two doors of a command server: a tool call and a listing, each run by the server's process on this worker."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any

import mcp.types
from tai42_contract.access_control import acting_principal
from tai42_contract.tools import current_person_wait

from tai42_skeleton.connectors.command_server.asking import CommandServerAsking, OwnerAsking
from tai42_skeleton.connectors.command_server.call_meta import call_meta
from tai42_skeleton.connectors.command_server.meta_keys import CALL_ID_KEY
from tai42_skeleton.connectors.command_server.platform_calls import (
    CarryingCall,
    CommandServerSession,
    enclosing_usage,
)
from tai42_skeleton.connectors.command_server.process_call import list_server_process, use_server_process
from tai42_skeleton.connectors.command_server.refusals import refusals_told
from tai42_skeleton.connectors.command_server.server_process import ServerProcess, ServerStart
from tai42_skeleton.connectors.command_server.session_spec import command_session_spec
from tai42_skeleton.runs.nested_calls import open_nested_calls


def _start_of(asking: CommandServerAsking) -> ServerStart:
    person = asking.person
    return ServerStart(asking=asking, spec=functools.partial(command_session_spec, person, asking.server))


async def call_command_server(
    asking: CommandServerAsking, tool_name: str, arguments: Mapping[str, Any]
) -> mcp.types.CallToolResult:
    """Call the server's tool ``tool_name``, waiting the server's call timeout for a start and again for the answer.

    Raises :class:`~tai42_skeleton.connectors.command_server.refusals.CommandServerRefusedError` where the
    call was refused before it ran, :class:`~tai42_skeleton.tools.mcp_start.McpStartPending` where the start
    outlasts the wait, and :class:`~tai42_contract.errors.ClientRequestNotRunError` where the server was
    never reached (its start failed, or its process was gone): sent again, the call starts another process.
    Any other failure of the request is raised as the MCP client raises it.

    While the call of an owner's server runs, the server may call the platform's tools under it; each such
    call ends before this one returns or raises.
    """
    timeout = asking.server.call_timeout_seconds
    with refusals_told():
        meta = await call_meta(asking)

        async def call(process: ServerProcess) -> mcp.types.CallToolResult:
            return await process.call_tool_mcp(tool_name, dict(arguments), meta=meta, timeout=timeout)

        if not isinstance(asking, OwnerAsking):
            return await use_server_process(_start_of(asking), call, wait=timeout)
        if meta is None:
            raise AssertionError("a call in the owner's session carries its id")
        # Read here: the process is used on the serving loop, outside the calling run's context.
        carrying = CarryingCall(
            meta[CALL_ID_KEY],
            asking,
            principal=acting_principal(),
            entries=open_nested_calls(),
            usage=enclosing_usage(),
            person_wait=current_person_wait(),
        )

        async def call_carrying(process: ServerProcess) -> mcp.types.CallToolResult:
            session = process.session
            if not isinstance(session, CommandServerSession):
                raise TypeError("a command server's transport constructs its own session class")
            async with session.in_flight(carrying):
                return await call(process)

        return await use_server_process(_start_of(asking), call_carrying, wait=timeout)


async def list_command_server(asking: CommandServerAsking) -> list[mcp.types.Tool]:
    """List the server's tools, waiting its start out; a listing whose caller stops waiting goes on, its server left up.

    Raises as :func:`call_command_server` does, but no start is left pending, and a process that was gone is
    started anew and asked once more here.
    """
    with refusals_told():
        return await list_server_process(_start_of(asking))
