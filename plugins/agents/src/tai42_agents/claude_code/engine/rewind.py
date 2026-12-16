"""The rewind of the conversation, and of the files where they are checkpointed, to before a turn.

The record is written before anything moves, and the cut is the last two writes: the record appended to the
transcript that cuts the conversation, then the turns ledger without the dropped turns. An engine that ends in
between leaves an act that the same rewind, asked again, finishes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from claude_agent_sdk import ClaudeSDKClient

from .commands import RewindState
from .conversation import ClientFactory, Conversation, ResumeRefused
from .error_codes import ErrorCode
from .protocol import FrameError
from .rewind_record import RewindRecord
from .rewind_state import read_rewind_progress
from .turn_point import NoTurnPointError, TurnPoint, find_turn_point
from .turns_ledger import TurnsLedger


class RewindRefused(Exception):  # noqa: N818 - the word of the code it carries
    """The rewind is refused and the conversation is not cut; ``error`` is what the session is told."""

    def __init__(self, message: str) -> None:
        """Take the text a person reads."""
        self.error = FrameError(code=ErrorCode.REWIND_REFUSED, message=message)
        super().__init__(message)


class Rewinder:
    """The rewinds of one engine home, one at a time."""

    def __init__(self, *, conversation: Conversation, turns: TurnsLedger, record: RewindRecord) -> None:
        """Take the owners of what a rewind reads and writes."""
        self._conversation = conversation
        self._turns = turns
        self._record = record

    async def rewind(
        self,
        turn: int,
        *,
        files_checkpointed: bool,
        engine_in_turn: bool,
        disconnect: Callable[[], Awaitable[None]],
        make_client: ClientFactory,
    ) -> bool:
        """Cut the conversation before ``turn``; whether the files were restored with it.

        The rewind the record names is answered as it ended where it was done, and is gone on with where it
        was not.

        Args:
            turn: The first turn to drop.
            files_checkpointed: Whether Claude Code keeps checkpoints of the files it changes.
            engine_in_turn: Whether the engine runs a turn of its own, or holds one the log does not have.
            disconnect: Ends the connected client, where there is one.
            make_client: Makes the client the files are restored on.

        Raises:
            RewindRefused: Nothing moved, unless an earlier act on the same turn had moved it.
            Exception: The SDK gave up on the restore, so the files may have moved, or the transcript could not
                be written; the record stands.
        """
        progress = read_rewind_progress(self._record, self._turns, turn)
        match progress.state:
            case RewindState.DONE_WITH_FILES:
                return True
            case RewindState.DONE_WITHOUT_FILES:
                return False
        recorded, message = progress.recorded, progress.message
        try:
            # Nothing is awaited from here to the disconnect: a turn of the engine's own that Claude Code begins
            # after what was read is ended by the disconnect, unseen.
            found = self._find_point(turn, message, engine_in_turn=engine_in_turn)
            if recorded is None:
                recorded = self._record.begin(turn, files_restored=files_checkpointed)
            await disconnect()
            if not recorded.files_done:
                if recorded.files_restored:
                    await self._restore_files(found.message, make_client)
                recorded = self._record.end_files(recorded)
        except RewindRefused:
            if recorded is not None:
                self._record.remove()
            raise
        self._conversation.cut(found.point, found.entry)
        self._turns.cut_before(turn)
        return recorded.files_restored

    def _find_point(self, turn: int, message: str | None, *, engine_in_turn: bool) -> TurnPoint:
        """Where the conversation stood before the turn, where the rewind can be made now."""
        if engine_in_turn:
            raise RewindRefused("the engine is running a turn of its own: rewind once it ends")
        try:
            return find_turn_point(turn, message, self._conversation.transcript())
        except NoTurnPointError as refusal:
            raise RewindRefused(str(refusal)) from refusal

    async def _restore_files(self, message: str, make_client: ClientFactory) -> None:
        try:
            connected = await self._conversation.connect(make_client)
        except ResumeRefused as refused:
            raise RewindRefused(refused.error.message) from refused
        try:
            await connected.client.rewind_files(message)
        except Exception as error:
            # The SDK raises Claude Code's own answer as a bare ``Exception``; its timeout is one too, with
            # the cause it came from, and a lost process has a type.
            if type(error) is Exception and error.__cause__ is None:
                raise RewindRefused(str(error)) from error
            raise
        finally:
            await _disconnect_whole(connected.client)


async def _disconnect_whole(client: ClaudeSDKClient) -> None:
    """Disconnect the client; one cancelled here is ended first, since a disconnect cut short leaves its subprocess."""
    ending = asyncio.ensure_future(client.disconnect())
    try:
        await asyncio.shield(ending)
    except asyncio.CancelledError:
        await asyncio.wait({ending})
        # An end that failed is what is raised.
        ending.result()
        raise
