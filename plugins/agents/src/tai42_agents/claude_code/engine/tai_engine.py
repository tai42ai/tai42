"""The engine inside the sandbox session: the entry of every ``Command``, run from the engine's home.

``FORK``, ``FORK_READ`` and ``REWIND_STATE`` each run beside a daemon or without one.

The directory of this module has no ``__init__.py``: it is run inside the session, and is no module of the
server's, which holds no Agent SDK.

Each command is a process of its own, and loading the Agent SDK takes it longer than all it does besides: a
command that needs the SDK imports what uses it as it runs.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from .commands import ENGINE_COMMAND, EXIT_FAILED, WHOLE_CONVERSATION, WORKSPACE_VARIABLE, Command
from .copy_store import read_copy
from .delivery import SpillRemovalError, remove_left_spills
from .life import StartRefused, start
from .protocol import FrameError, StartFrame
from .redaction import RedactionFailed, redact_owed
from .relay import relay
from .rewind_state import rewind_state
from .shutdown import RedactOwed, settle

#: The working directory of every command; relative, since the kernel bounds the length of a socket's path.
ENGINE_HOME: Final = Path()

_USAGE: Final = f"usage: {' '.join(ENGINE_COMMAND)} " + " | ".join(
    (
        Command.START,
        Command.ATTACH,
        Command.SETTLE,
        f"{Command.FORK} <turn>|{WHOLE_CONVERSATION}",
        f"{Command.FORK_READ} <copy's id> <offset> <length>",
        f"{Command.REWIND_STATE} <turn>",
    )
)


class _ForkRefused(Exception):  # noqa: N818 - the word of what the command did
    """The conversation has no point to copy up to; the text is the one a person reads."""


def session_workspace() -> Path:
    """The session's workspace, as the holder names it to the command."""
    return Path(os.environ[WORKSPACE_VARIABLE])


def pay_owed_redaction() -> FrameError | None:
    """Redact the kept store where that is owed, and say why where it stays owed."""
    try:
        redact_owed(ENGINE_HOME, Path.home())
    except RedactionFailed as failure:
        return FrameError(code=failure.code, message=failure.message)
    return None


def ready_home(redact_owed: RedactOwed, workspace: Path) -> None:
    """The daemon's steps before its life, with no Claude Code running yet; a refusal raises ``StartRefused``."""
    # What a life that ended without its shutdown owes, whatever this one is told.
    if (failure := redact_owed()) is not None:
        raise StartRefused(
            f"the engine cannot start until the kept transcript is redacted: {failure.message}; "
            "closing the session removes its disks"
        )
    # Here alone: an engine that failed may leave a holder still reading its last frames.
    try:
        remove_left_spills(workspace)
    except SpillRemovalError as failure:
        raise StartRefused(
            f"the engine cannot start until what an ended engine spilled is removed: {failure}; "
            "removing that path from the workspace lets it start"
        ) from failure


def _run_daemon(start_frame: StartFrame, listening: Callable[[], None]) -> None:
    from .composition import run_engine

    workspace = session_workspace()
    ready_home(pay_owed_redaction, workspace)
    asyncio.run(
        run_engine(start_frame, listening, engine_home=ENGINE_HOME, workspace=workspace, redact_owed=pay_owed_redaction)
    )


def _copy_conversation(turn: int | None) -> str:
    from .conversation import Conversation
    from .fork import copy_conversation
    from .rewind_record import RewindRecord
    from .turn_point import NoTurnPointError
    from .turns_ledger import TurnsLedger

    workspace = session_workspace()
    conversation = Conversation(
        engine_home=ENGINE_HOME,
        workspace=workspace,
        turns=TurnsLedger(ENGINE_HOME),
        rewind_record=RewindRecord(ENGINE_HOME),
    )
    try:
        return asyncio.run(
            copy_conversation(
                engine_home=ENGINE_HOME,
                workspace=workspace,
                conversation_id=conversation.stored_id(),
                turn=turn,
            )
        )
    except NoTurnPointError as refusal:
        raise _ForkRefused(str(refusal)) from refusal


def _print_result(act: Callable[[], str]) -> int:
    """Print the line ``act`` returns, nothing where it is empty; a failure is ``EXIT_FAILED``, its text on stderr."""
    try:
        line = act()
    except (_ForkRefused, RedactionFailed) as failure:
        # Their text is whole, the cause's type in it where it has one.
        sys.stderr.write(f"{failure}\n")
        return EXIT_FAILED
    except Exception as error:
        sys.stderr.write(f"{type(error).__name__}: {error}\n")
        return EXIT_FAILED
    if line:
        sys.stdout.write(f"{line}\n")
    return 0


def _are_numbers(*arguments: str) -> bool:
    return all(argument.isascii() and argument.isdigit() for argument in arguments)


def main(arguments: Sequence[str]) -> int:
    """Run the command of ``arguments``, and return the process's exit status."""
    match arguments:
        case [Command.START]:
            return start(ENGINE_HOME, sys.stdin.buffer.read(), _run_daemon)
        case [Command.ATTACH]:
            return relay(ENGINE_HOME)
        case [Command.SETTLE]:
            return settle(ENGINE_HOME, pay_owed_redaction)
        case [Command.FORK, point] if point == WHOLE_CONVERSATION:
            return _print_result(lambda: _copy_conversation(None))
        case [Command.FORK, turn] if _are_numbers(turn):
            return _print_result(lambda: _copy_conversation(int(turn)))
        case [Command.FORK_READ, copy_id, offset, length] if _are_numbers(offset, length):
            return _print_result(
                lambda: read_copy(engine_home=ENGINE_HOME, copy_id=copy_id, offset=int(offset), length=int(length))
            )
        case [Command.REWIND_STATE, turn] if _are_numbers(turn):
            return _print_result(lambda: rewind_state(ENGINE_HOME, int(turn)))
        case _:
            sys.stderr.write(f"{_USAGE}\n")
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
