"""A server's files prepared and its tools listed before its record is written.

It runs in the owner's session, in a directory of its own that goes with it, so the server that
stands is not touched by a write that fails. Its listing is a start like any other: its process runs
from the places a start runs from, in a directory holding nothing of the launch.
"""

from __future__ import annotations

import functools
import posixpath
import shlex
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

import mcp.types
from tai42_contract.connectors.providers import LaunchPrepare
from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError, SandboxSession
from tai42_kit.sandbox import sandbox_settings
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.connectors.command_server.asking import CommandServer
from tai42_skeleton.connectors.command_server.awake_session import awake_session
from tai42_skeleton.connectors.command_server.directory import (
    fill_directory,
    remove_directory,
    remove_directory_logged,
    server_directory,
)
from tai42_skeleton.connectors.command_server.process_call import late_start_logged
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError, refusals_told
from tai42_skeleton.connectors.command_server.server_process import (
    ServerProcess,
    launch_env,
    put_in_place,
    start_lifetime,
)
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key
from tai42_skeleton.connectors.command_server.session_spec import command_session_spec
from tai42_skeleton.tools.mcp_start import start_listing


@dataclass(frozen=True, kw_only=True)
class ListedServer:
    """What a server's save keeps: the prepared files by their path, and the tools the server listed."""

    prepared: dict[str, str]
    tools: list[mcp.types.Tool]


class SaveStepFailedError(Exception):
    """A step of a server's save failed or was refused; the text is the step's."""


async def prepare_and_list(server: CommandServer) -> ListedServer:
    """Write ``server``'s files, run its ``prepare``, start it and list its tools, within the start budget.

    A caller that stops waiting does not end it. Its process is ended and its directory removed
    whatever the outcome. The first step that fails raises :class:`SaveStepFailedError`.
    """
    try:
        return await start_listing(
            functools.partial(_run_steps, server),
            title=server.title,
            # A start of its own: two saves of one server list two definitions.
            key=object(),
            wait=None,
            lifetime=start_lifetime(server),
            on_late_outcome=late_start_logged(server.title),
        )
    except (SandboxError, CommandServerRefusedError, TimeoutError) as exc:
        raise SaveStepFailedError(str(exc)) from exc


async def _run_steps(server: CommandServer) -> ListedServer:
    with refusals_told():
        session = await awake_session(
            command_workspace_key(server.owner, server.profile_name),
            functools.partial(command_session_spec, server.owner, server),
        )
    directory = f"{server_directory(server.type_id, server.connector_id)}.{uuid.uuid4().hex}"
    timeout_seconds = sandbox_settings().file_transfer_timeout_seconds
    try:
        await fill_directory(session, directory, server.launch.files, timeout_seconds=timeout_seconds)
        prepare = server.launch.prepare
        prepared = {} if prepare is None else await _prepare(session, directory, server, prepare)
        # The listing's process finds nothing of the prepare where it runs, as a start finds nothing of its own.
        await remove_directory(session, directory, timeout_seconds=timeout_seconds)
        return ListedServer(prepared=prepared, tools=await _list(session, directory, server, prepared))
    finally:
        await finish_through_cancellation(
            remove_directory_logged(session, directory, timeout_seconds=timeout_seconds),
            what=f"the removal of {directory}",
        )


async def _prepare(
    session: SandboxSession, directory: str, server: CommandServer, prepare: LaunchPrepare
) -> dict[str, str]:
    """Run ``prepare`` in ``directory``; the files it keeps, by their path there."""
    command = shlex.join(prepare.command)
    ran = await session.exec(
        prepare.command, cwd=directory, env=launch_env(server), timeout_seconds=start_lifetime(server)
    )
    if ran.output_truncated:
        raise SaveStepFailedError(f"{command} was ended: it wrote more than the output bound")
    if ran.exit_code != 0:
        said = ran.stderr.strip() or ran.stdout.strip()
        raise SaveStepFailedError(f"{command} exited with status {ran.exit_code}" + (f": {said}" if said else ""))
    return {name: await _kept_text(session, directory, name, command) for name in prepare.keeps}


async def _kept_text(session: SandboxSession, directory: str, name: str, command: str) -> str:
    try:
        return (await session.get_file(posixpath.join(directory, name))).decode()
    except SandboxFileNotFoundError as exc:
        raise SaveStepFailedError(f"{command} wrote no {name}") from exc
    except UnicodeDecodeError as exc:
        raise SaveStepFailedError(f"{name}, which {command} wrote, is not UTF-8 text") from exc


async def _list(
    session: SandboxSession, directory: str, server: CommandServer, prepared: Mapping[str, str]
) -> list[mcp.types.Tool]:
    try:
        arguments = await put_in_place(session, server, prepared, directory=directory)
        env = launch_env(server)
        async with ServerProcess(server, session, directory=directory, arguments=arguments, env=env) as process:
            return await process.list_tools()
    except Exception as exc:
        # The client raises whatever ended the start or the request, under no common class.
        raise SaveStepFailedError(str(exc)) from exc
