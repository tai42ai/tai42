"""The rewind, asked of the engine; where the engine ends inside it, read from what it left on the home."""

from __future__ import annotations

from typing import Final
from uuid import uuid4

from tai42_contract.agent_kinds import RewindResult, SessionRuntime
from tai42_contract.sandbox import SandboxError, SessionSandbox

from tai42_agents.claude_code.engine.commands import Command, RewindState
from tai42_agents.claude_code.engine.protocol import FrameError, RewindFrame, RewindResultFrame
from tai42_agents.claude_code.kind.conversation_commands import (
    ConversationCommandError,
    run_conversation_command,
    unreadable_output,
)
from tai42_agents.claude_code.kind.delivery import (
    Delivery,
    DeliveryEndedError,
    EngineGoneError,
    HoldDroppedError,
)
from tai42_agents.claude_code.kind.home import SessionCommandError, SessionHome
from tai42_agents.claude_code.settings import deployment_settings

_MAY_HAVE_MOVED: Final = (
    "the files may be restored to its point already and the conversation may be cut already: rewind again to finish it"
)


class RewindRefusedError(Exception):
    """The conversation is not known to be cut; the text is the one a person reads."""


async def rewind_conversation(
    rt: SessionRuntime, delivery: Delivery, session_home: SessionHome, turn: int
) -> RewindResult:
    """Take the conversation, and the files where they are checkpointed, back to before ``turn``.

    Asked again for the same turn, it finishes what an engine's end left, or gives the result of what was done.

    Raises:
        RewindRefusedError: The engine refused, or ended before the rewind was done, or left nothing readable, or
            the relays failed inside the rewind with the engine up: how far it got is not known.
        DeliveryEndedError: The hold ended, or the relays had failed before the engine was asked.
    """
    try:
        reply = await _request(delivery, RewindFrame(id=uuid4().hex, turn=turn))
    except DeliveryEndedError as ended:
        if not isinstance(ended.cause, EngineGoneError):
            raise
        return await _read_what_was_left(rt.sandbox, session_home, turn, engine_end=ended)
    if isinstance(reply.error, FrameError):
        raise RewindRefusedError(reply.error.message)
    return RewindResult(files_restored=reply.files_restored is True)


async def _request(delivery: Delivery, frame: RewindFrame) -> RewindResultFrame:
    if not delivery.is_open:
        # A frame posted now would wait for the next engine and cut the conversation there, with no one told.
        end = await delivery.wait_end()
        if end is None:
            raise RuntimeError("a rewind before the session's engine was started")
        raise DeliveryEndedError(end)
    try:
        reply = await delivery.request(frame)
    except DeliveryEndedError as ended:
        if isinstance(ended.cause, EngineGoneError | HoldDroppedError):
            raise
        raise RewindRefusedError(
            f"the end of the rewind to turn {frame.turn} is not known: {ended}; {_MAY_HAVE_MOVED}"
        ) from ended
    if not isinstance(reply, RewindResultFrame):
        raise TypeError(f"a rewind was answered by {type(reply).__name__}")
    return reply


async def _read_what_was_left(
    sandbox: SessionSandbox, session_home: SessionHome, turn: int, *, engine_end: DeliveryEndedError
) -> RewindResult:
    seconds = deployment_settings().exec_timeout_seconds
    try:
        home = await session_home.read(sandbox, timeout_seconds=seconds)
        line = await run_conversation_command(sandbox, home, Command.REWIND_STATE, str(turn), timeout_seconds=seconds)
        state = _read_state(line)
    except (ConversationCommandError, SessionCommandError, SandboxError) as error:
        raise RewindRefusedError(
            f"the engine ended during the rewind to turn {turn} and its home could not be read: {error}; rewind again"
        ) from error
    if state is RewindState.NONE:
        raise RewindRefusedError(str(engine_end)) from engine_end
    if state is RewindState.PENDING:
        raise RewindRefusedError(
            f"the engine ended during the rewind to turn {turn}; {_MAY_HAVE_MOVED}"
        ) from engine_end
    return RewindResult(files_restored=state is RewindState.DONE_WITH_FILES)


def _read_state(line: str) -> RewindState:
    try:
        return RewindState(line)
    except ValueError as error:
        raise unreadable_output(Command.REWIND_STATE, line) from error


__all__ = ["RewindRefusedError", "rewind_conversation"]
