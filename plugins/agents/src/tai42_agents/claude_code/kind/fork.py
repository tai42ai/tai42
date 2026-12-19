"""The fork: the source session's conversation carried into the home of the session made from it.

The source's engine copies the conversation beside the one it keeps. The copy is read through the source's exec
channel and written through the new session's, so no more than one piece of it is held here.
"""

from __future__ import annotations

import base64
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.sandbox import SessionSandbox
from tai42_kit.utils.byte_text import byte_count_text

from tai42_agents.claude_code.declaration import engine_home
from tai42_agents.claude_code.engine.commands import EXIT_FAILED, WHOLE_CONVERSATION, Command
from tai42_agents.claude_code.engine.conversation_files import (
    CLAUDE_CODE_DIRECTORY,
    CONVERSATION_ID_FILE,
    COPY_STORE,
    projects_directory,
    transcript_name,
)
from tai42_agents.claude_code.engine.relay import OUTPUT_BOUND_VARIABLE
from tai42_agents.claude_code.kind.conversation_commands import (
    CommandExitError,
    run_conversation_command,
    unreadable_output,
)
from tai42_agents.claude_code.kind.home import (
    SessionHome,
    read_session_home,
    run_session_command,
    write_engine_code,
    write_home_file,
)
from tai42_agents.claude_code.settings import deployment_settings

_COPY_LINE: Final = re.compile(r"(\S+) ([1-9][0-9]*) (\S+)")


class ForkError(Exception):
    """The conversation could not be carried over; the text is the one a person reads."""


@dataclass(frozen=True)
class _Copy:
    """The copy in the source's home: its conversation id, its size, and the name of its project's directory."""

    conversation_id: str
    size: int
    directory: str


async def fork_conversation(
    rt: SessionRuntime, session_home: SessionHome, source: SessionSandbox, turn: int | None
) -> None:
    """Carry the conversation of ``source`` as it stood before ``turn``, or as it stands, into the session of ``rt``.

    Run again, it leaves the one conversation it carried last. Where there is nothing to carry, nothing is written
    to the session of ``rt``.

    Raises:
        ForkError: The source's engine failed the copy with its text, the source's point refused among such
            failures; a piece read is not the one asked for; or the deployment's settings let no piece through.
        ConversationCommandError: A command of the source's engine ended in any other way, or printed what it
            never does.
        SessionCommandError: Either session's exec holds no ``HOME``, or a write under either home failed.
        SandboxError: The sandbox could not run a command, or the command passed its deadline.
    """
    settings = deployment_settings()
    seconds = settings.exec_timeout_seconds
    piece_bytes = _piece_bytes(settings.exec_output_bytes)
    source_home = await read_session_home(source, timeout_seconds=seconds)
    await write_engine_code(source, source_home, timeout_seconds=seconds)
    copy = await _copy_in_source(source, source_home, turn, timeout_seconds=seconds)
    if copy is None:
        return
    target_home = await session_home.read(rt.sandbox, timeout_seconds=seconds)
    await _transfer(
        source, source_home, rt.sandbox, target_home, copy, piece_bytes=piece_bytes, timeout_seconds=seconds
    )
    await run_session_command(
        source, ["rm", "-rf", f"{engine_home(source_home)}/{COPY_STORE}"], timeout_seconds=seconds
    )
    # Last: a session whose copy is not whole goes on with no conversation.
    await write_home_file(
        rt.sandbox,
        f"{engine_home(target_home)}/{CONVERSATION_ID_FILE}",
        f"{copy.conversation_id}\n".encode(),
        timeout_seconds=seconds,
    )


def _piece_bytes(output_bytes: int) -> int:
    """The most bytes whose base64 stays under ``output_bytes``."""
    piece_bytes = (output_bytes - 1) // 4 * 3
    if piece_bytes == 0:
        raise ForkError(
            f"{OUTPUT_BOUND_VARIABLE} is {output_bytes}, under which no piece of a conversation is read; "
            "set it to 5 or more"
        )
    return piece_bytes


async def _copy_in_source(
    source: SessionSandbox, source_home: str, turn: int | None, *, timeout_seconds: float
) -> _Copy | None:
    """Have the source's engine make the copy; ``None`` where there is nothing to copy."""
    point = WHOLE_CONVERSATION if turn is None else str(turn)
    try:
        line = await run_conversation_command(source, source_home, Command.FORK, point, timeout_seconds=timeout_seconds)
    except CommandExitError as error:
        if error.exit_code == EXIT_FAILED and error.stderr:
            raise ForkError(error.stderr) from error
        raise
    if not line:
        return None
    fields = _COPY_LINE.fullmatch(line)
    if fields is None:
        raise unreadable_output(Command.FORK, line)
    conversation_id, size, directory = fields.groups()
    return _Copy(conversation_id, int(size), directory)


async def _transfer(
    source: SessionSandbox,
    source_home: str,
    target: SessionSandbox,
    target_home: str,
    copy: _Copy,
    *,
    piece_bytes: int,
    timeout_seconds: float,
) -> None:
    """Write the copy into the target's home, piece after piece, in place of what an earlier run left there."""
    project = projects_directory(Path(target_home, CLAUDE_CODE_DIRECTORY)) / copy.directory
    directory = shlex.quote(str(project))
    await run_session_command(
        target, ["sh", "-c", f"rm -rf {directory} && mkdir -p {directory}"], timeout_seconds=timeout_seconds
    )
    append = f"cat >> {shlex.quote(str(project / transcript_name(copy.conversation_id)))}"
    for offset in range(0, copy.size, piece_bytes):
        length = min(piece_bytes, copy.size - offset)
        piece = await _read_piece(source, source_home, copy, offset, length, timeout_seconds=timeout_seconds)
        await run_session_command(target, ["sh", "-c", append], stdin=piece, timeout_seconds=timeout_seconds)


async def _read_piece(
    source: SessionSandbox, source_home: str, copy: _Copy, offset: int, length: int, *, timeout_seconds: float
) -> bytes:
    encoded = await run_conversation_command(
        source,
        source_home,
        Command.FORK_READ,
        copy.conversation_id,
        str(offset),
        str(length),
        timeout_seconds=timeout_seconds,
    )
    try:
        piece = base64.b64decode(encoded, validate=True)
    except ValueError as error:
        # Not quoted: it may be a piece of the conversation.
        raise ForkError(f"the piece of the conversation's copy at byte {offset} is not base64: {error}") from error
    if len(piece) != length:
        raise ForkError(
            f"the piece of the conversation's copy at byte {offset} holds {byte_count_text(len(piece))} of {length}"
        )
    return piece


__all__ = ["ForkError", "fork_conversation"]
