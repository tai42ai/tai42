"""One relay: the exec that joins the engine's socket and carries frames both ways between it and the worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto

from pydantic import SecretStr
from tai42_contract.sandbox import (
    SandboxError,
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxStreamChunk,
    SandboxStreamExit,
    SessionSandbox,
)

from tai42_agents.claude_code.declaration import ENGINE_HOME, HOME_PATH
from tai42_agents.claude_code.engine.codec import read_up_frame
from tai42_agents.claude_code.engine.commands import ENGINE_COMMAND, Command
from tai42_agents.claude_code.engine.protocol import RelayEndFrame, UpFrame
from tai42_agents.claude_code.engine.relay import EXIT_NO_DAEMON, OUTPUT_BOUND_VARIABLE

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class RelaySettings:
    """The bounds a relay runs by, as the deployment's settings read.

    A relay started after the session's deadline lives ``exec_timeout_seconds``.
    """

    frame_max_bytes: int
    exec_output_bytes: int
    exec_timeout_seconds: float


class RelayEnd(Enum):
    """Why a relay ended."""

    #: The exec's deadline passed.
    DEADLINE = auto()
    #: The relay stopped before the frame that would take its output past its bound.
    OUTPUT_BOUND = auto()
    #: The sandbox killed the exec at the sandbox's own output bound.
    KILLED = auto()
    #: The connection to the engine closed.
    CLOSED = auto()
    #: No engine accepted the connection.
    REFUSED = auto()
    #: The exec ended with any other status, or the sandbox could not run it.
    FAILED = auto()


class Relay:
    """A running relay.

    ``end``, and ``failure``, the cause of a ``RelayEnd.FAILED``, are set once ``read`` gave ``None``.
    """

    def __init__(self, handle: SandboxExecHandle, settings: RelaySettings) -> None:
        """Take the output of the exec ``handle`` from here on."""
        self._handle = handle
        self._settings = settings
        self._stdout = asyncio.StreamReader()
        self._stderr = bytearray()
        self._bounded = False
        self._exec_end = RelayEnd.CLOSED
        self._receiving = asyncio.create_task(self._receive())
        self.end: RelayEnd | None = None
        self.failure: str | None = None

    @classmethod
    async def start(cls, sandbox: SessionSandbox, settings: RelaySettings, *, expires_at: datetime) -> Relay:
        """Start a relay that lives until the session's deadline ``expires_at``."""
        remaining = (expires_at - datetime.now(UTC)).total_seconds()
        handle = await sandbox.exec_start(
            [*ENGINE_COMMAND, Command.ATTACH],
            cwd=ENGINE_HOME,
            env={"HOME": SecretStr(HOME_PATH), OUTPUT_BOUND_VARIABLE: SecretStr(str(settings.exec_output_bytes))},
            timeout_seconds=max(remaining, settings.exec_timeout_seconds),
        )
        return cls(handle, settings)

    async def _receive(self) -> None:
        try:
            async for item in self._handle.output:
                if not isinstance(item, SandboxStreamChunk):
                    self._exited(item)
                elif item.stream == "stdout":
                    self._stdout.feed_data(item.data)
                else:
                    self._stderr += item.data
        except SandboxExecTimeoutError:
            self._exec_end = RelayEnd.DEADLINE
        except SandboxError as error:
            self._exec_end = RelayEnd.FAILED
            self.failure = str(error)
        finally:
            self._stdout.feed_eof()

    def _exited(self, status: SandboxStreamExit) -> None:
        if status.output_truncated:
            self._exec_end = RelayEnd.KILLED
        elif status.exit_code == EXIT_NO_DAEMON:
            self._exec_end = RelayEnd.REFUSED
        elif status.exit_code != 0:
            self._exec_end = RelayEnd.FAILED
            self.failure = f"exit status {status.exit_code}: {self._stderr.decode(errors='replace').strip()}"

    async def read(self, fetch: Callable[[str], Awaitable[bytes]]) -> UpFrame | None:
        """The engine's next frame, or ``None`` once the relay ended; ``fetch`` reads a spilled payload's file.

        Raises ``ProtocolFault`` at what is no frame.
        """
        while True:
            frame = await read_up_frame(self._stdout, max_body_bytes=self._settings.frame_max_bytes, fetch=fetch)
            if frame is None:
                break
            if not isinstance(frame, RelayEndFrame):
                return frame
            self._bounded = True
        await self._receiving
        self.end = RelayEnd.OUTPUT_BOUND if self._bounded else self._exec_end
        logger.info(
            "the engine's relay ended: %s; %s", self.end.name, self.failure or self._stderr.decode(errors="replace")
        )
        return None

    async def write(self, data: bytes) -> None:
        """Write a frame's bytes; raises ``SandboxError`` where the relay takes no more."""
        if self._bounded:
            raise SandboxError("the relay ended at its output bound")
        await self._handle.write_stdin(data)

    async def close(self) -> None:
        """End the exec and what is read of it."""
        self._receiving.cancel()
        try:
            await asyncio.wait([self._receiving])
        finally:
            await self._handle.kill()
