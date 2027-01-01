"""A command server's process: one MCP server in its person's sandbox session, pooled for as long as it is called.

A process is pooled under what it was started with: its server's title, the person whose session it
runs in, the connection it runs for where it runs for one, the moment that connection's credential or
that server's listing was written, the sandbox profile, and the directory, command line, environment and
files of its start. A changed one starts another process, and the old one is called no more and ends at
its idle end.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, override

from fastmcp import Client
from pydantic import SecretStr
from tai42_contract.errors import ClientConnectError
from tai42_contract.sandbox import (
    SandboxError,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
)
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.sandbox import sandbox_settings
from tai42_kit.transport import SandboxProcessTransport

from tai42_skeleton.connectors.command_server.asking import CommandServer, CommandServerAsking, ConnectionAsking
from tai42_skeleton.connectors.command_server.awake_session import awake_session
from tai42_skeleton.connectors.command_server.directory import (
    content_digest,
    fill_directory,
    place_files,
    placed_arguments,
    server_directory,
)
from tai42_skeleton.connectors.command_server.platform_calls import CommandServerSession
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key


@dataclass(frozen=True, kw_only=True)
class ServerStart:
    """What a server process is started from.

    ``spec`` makes the session's spec, on the key :attr:`workspace_key`; it is asked for only where
    the start creates or wakes the session, and an exception it raises that is no
    :class:`SandboxError` fails the start as it is. It runs in no caller's context.
    """

    asking: CommandServerAsking
    spec: Callable[[], Awaitable[SandboxSessionSpec]]

    @property
    def title(self) -> str:
        """The server's title."""
        return self.asking.server.title

    @property
    def person(self) -> str:
        """The person whose session the process runs in: the connection's owner, or the server's."""
        return self.asking.person

    @property
    def profile(self) -> str:
        """The name of the sandbox profile the session runs under."""
        return self.asking.server.profile_name

    @property
    def workspace_key(self) -> str:
        """The key of the session the process runs in: its person's under the profile."""
        return command_workspace_key(self.person, self.profile)

    @property
    def directory(self) -> str:
        """The workspace directory the process runs in."""
        return server_directory(self.asking.server.type_id, self.asking.server.connector_id)

    @property
    def prepared(self) -> Mapping[str, str]:
        """The files the server's save kept, by their path; none for a server that runs for a connection."""
        return {} if isinstance(self.asking, ConnectionAsking) else self.asking.prepared

    @property
    def files(self) -> dict[str, str]:
        """The files the process is started from by their path, the prepared ones over the launch's."""
        return {**self.asking.server.launch.files, **self.prepared}

    @property
    def env(self) -> dict[str, SecretStr]:
        """The process's environment, the connection's values over the launch's."""
        launched = launch_env(self.asking.server)
        return {**launched, **self.asking.env} if isinstance(self.asking, ConnectionAsking) else launched

    def identity(self) -> dict[str, str | None]:
        """What the process is pooled under."""
        asking = self.asking
        if isinstance(asking, ConnectionAsking):
            connection_id, written_at = asking.connection_id, asking.credential_written_at
        else:
            connection_id, written_at = None, asking.listed_at
        return {
            "title": self.title,
            "person": self.person,
            "connection_id": connection_id,
            "written_at": written_at.isoformat(),
            "profile": self.profile,
            "started_from": self._started_from(),
        }

    def _started_from(self) -> str:
        """One digest of what the process is started from: an identity is told in errors, a file or a secret is not."""
        launch = self.asking.server.launch
        started_from = {
            "directory": self.directory,
            "command": [launch.command, *launch.args],
            "env": {name: value.get_secret_value() for name, value in self.env.items()},
            "files": self.files,
        }
        return content_digest(started_from)


def launch_env(server: CommandServer) -> dict[str, SecretStr]:
    """The environment the launch of ``server`` declares."""
    return {name: SecretStr(value) for name, value in server.launch.env.items()}


class ServerProcess(Client[SandboxProcessTransport]):
    """The MCP client of one server process, with the sandbox session the process runs in."""

    def __init__(
        self,
        server: CommandServer,
        sandbox_session: SandboxSession,
        *,
        directory: str,
        arguments: Sequence[str],
        env: Mapping[str, SecretStr],
        idle_seconds: float | None = None,
    ) -> None:
        """Describe the process of ``server`` in ``directory`` of ``sandbox_session``.

        Entering the client starts the launch's command with ``arguments`` under ``env``;
        ``idle_seconds`` is how long its pool keeps it unused.
        """
        launch = server.launch
        if launch.command is None:
            raise ValueError(f"the sandbox launch of MCP server {server.title!r} names no command")
        super().__init__(
            SandboxProcessTransport(
                sandbox_session,
                [launch.command, *arguments],
                name=server.title,
                env=env,
                cwd=directory,
                session_class=CommandServerSession,
            ),
            name=server.title,
        )
        self.sandbox_session = sandbox_session
        self.idle_seconds = idle_seconds


def start_lifetime(server: CommandServer) -> float:
    """How long one start of ``server`` may take, in seconds: a session's create, then a server's own start."""
    return sandbox_settings().create_timeout_seconds + server.probe_timeout_seconds


class ServerProcessClient(FastMCPClient):
    """The pool of server processes, leased with ``start``, a :class:`ServerStart`.

    A process no lease holds for its session's idle time is ended. A start that is refused raises the
    refusal; one that fails raises :class:`ClientConnectError`.
    """

    def _connect_seconds(self, **kwargs: Any) -> float | None:
        start: ServerStart = kwargs["start"]
        return start_lifetime(start.asking.server)

    def _connect_ran_out(self, seconds: float) -> ClientConnectError:
        return ClientConnectError(f"the MCP server did not start within the start budget {seconds}s")

    def _idle_seconds(self, client: Client) -> float | None:
        if not isinstance(client, ServerProcess):
            raise TypeError("the pool of server processes creates no other client")
        return client.idle_seconds

    def _identity(self, **kwargs: Any) -> dict:
        start: ServerStart = kwargs["start"]
        return start.identity()

    @override
    def _build_options(self, **kwargs: Any) -> dict:
        # The identity holds all a process is started from: two starts of one identity are one start.
        return {}

    async def _create(self, **kwargs: Any) -> Client:
        start: ServerStart = kwargs["start"]
        try:
            session = await awake_session(start.workspace_key, start.spec)
            idle_seconds = (await session.info()).ttl_seconds
            process = ServerProcess(
                start.asking.server,
                session,
                directory=start.directory,
                arguments=await put_in_place(session, start.asking.server, start.prepared, directory=start.directory),
                env=start.env,
                idle_seconds=idle_seconds,
            )
            try:
                return await self._connect(process)
            except Exception as exc:
                raise _start_failed(start, exc) from exc
        except SandboxRefusedError:
            raise
        except SandboxError as exc:
            raise _start_failed(start, exc) from exc

    def _request_was_not_run(self, exc: BaseException, *, alone: bool) -> bool:
        return isinstance(exc, SandboxSessionNotFoundError) or super()._request_was_not_run(exc, alone=alone)

    def _is_disconnection_error(self, exc: BaseException) -> bool:
        # The touch before a request finds the session gone, and the process with it.
        return isinstance(exc, SandboxSessionNotFoundError) or super()._is_disconnection_error(exc)


async def put_in_place(
    session: SandboxSession, server: CommandServer, prepared: Mapping[str, str], *, directory: str
) -> list[str]:
    """Make ``directory``, where the process runs, and the places of ``server``'s files; its command's arguments.

    The places lie beside the server's own directory, whichever directory the process runs in. ``prepared``, the
    files the server's save kept, are placed apart, so a change of the launch's files alone leaves them at their
    path: a program may keep what it built from them by that path.
    """
    timeout_seconds = sandbox_settings().file_transfer_timeout_seconds
    await fill_directory(session, directory, {}, timeout_seconds=timeout_seconds)
    beside = server_directory(server.type_id, server.connector_id)
    given = {path: text for path, text in server.launch.files.items() if path not in prepared}
    placed: dict[str, str] = {}
    for kind, files in (("prepared", prepared), ("files", given)):
        placed |= await place_files(session, beside, kind, files, timeout_seconds=timeout_seconds)
    return placed_arguments(server.launch.args, placed)


def _start_failed(start: ServerStart, cause: Exception) -> ClientConnectError:
    return ClientConnectError(f"MCP server {start.title!r} did not start in its sandbox: {cause}")
