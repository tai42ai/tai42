"""The conversation the engine is in: the id Claude Code gave it, and what each connect goes on from.

The id stands in the file ``sdk-session-id`` of the engine's home while there is a conversation to go on with;
without it the next connect begins a new one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import ClaudeSDKClient, ConversationResetMessage, Message, ResultError, SystemMessage

from .conversation_files import CONVERSATION_ID_FILE
from .cut_point import AsItStands, Cleared, EndsAt, read_conversation_end
from .error_codes import ErrorCode
from .file_replacement import replace_file
from .protocol import FrameError
from .rewind_record import RewindRecord
from .transcript import Transcript, read_transcript
from .turns_ledger import TurnsLedger


@dataclass(frozen=True)
class ConnectPoint:
    """What a connect goes on from."""

    resume: str | None
    """The conversation's id; ``None`` begins a new one."""

    resume_session_at: str | None
    """The entry a cut left the conversation at; ``None`` is its end."""

    transcript: Transcript
    """The conversation's transcript as the connect found it, with no entry for a new one."""


@dataclass(frozen=True)
class Connected:
    """A connected client, and what it went on from."""

    client: ClaudeSDKClient
    point: ConnectPoint


ClientFactory = Callable[[ConnectPoint], ClaudeSDKClient]


class ResumeRefused(Exception):  # noqa: N818 - the word of what Claude Code did
    """Claude Code read the resume and refused it; ``error`` is what the session is told."""

    def __init__(self, refusal: ResultError) -> None:
        """Take the binary's own text."""
        self.error = FrameError(code=ErrorCode.RESUME_FAILED, message=str(refusal))
        super().__init__(self.error.message)


class Conversation:
    """The conversation of one engine home, its stored id among the files that name its turns."""

    def __init__(self, *, engine_home: Path, workspace: Path, turns: TurnsLedger, rewind_record: RewindRecord) -> None:
        """Name the home and the project; nothing is read or written yet."""
        self._path = engine_home / CONVERSATION_ID_FILE
        self._workspace = workspace
        self._turns = turns
        self._rewind_record = rewind_record

    def stored_id(self) -> str | None:
        """The conversation the next connect goes on with; ``None`` where it begins a new one.

        Raises:
            ValueError: the file holds no id.
        """
        try:
            stored = self._path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        if not stored:
            raise ValueError(f"{self._path} holds no conversation id")
        return stored

    def transcript(self) -> Transcript:
        """The stored conversation's transcript as it stands, with no entry where no id is stored."""
        return read_transcript(self._workspace, self.stored_id())

    def read_message(self, message: Message) -> None:
        """Follow the conversation through a message of the client's; every one of them is handed here.

        Only an ``init`` names the conversation Claude Code is in: after a reset, the messages before the
        next one still carry the id of the conversation that ended.
        """
        if isinstance(message, ConversationResetMessage):
            self._end()
        elif isinstance(message, SystemMessage) and message.subtype == "init":
            reported = message.data["session_id"]
            if reported != self.stored_id():
                replace_file(self._path, f"{reported}\n".encode(), sibling_suffix=".new", mode=0o644)

    async def connect(self, make_client: ClientFactory) -> Connected:
        """Connect a client where the conversation stands, or on a new one where none is stored.

        Raises:
            ResumeRefused: Claude Code refused the resume; the conversation's files are as they were, but for
                the line of a cut the conversation had gone on from, which leaves before the connect.
        """
        point = self._connect_point()
        client = make_client(point)
        try:
            await client.connect()
        except ResultError as refusal:
            if point.resume is None:
                raise
            raise ResumeRefused(refusal) from refusal
        return Connected(client, point)

    async def connect_in_turn(self, make_client: ClientFactory, report: Callable[[FrameError], None]) -> Connected:
        """Connect as ``connect`` does, and where the resume is refused ``report`` it and begin a new conversation."""
        try:
            return await self.connect(make_client)
        except ResumeRefused as refused:
            # Before the files go: an end of the engine in between leaves the loss on the session's log.
            report(refused.error)
            self._end()
        return await self.connect(make_client)

    def _connect_point(self) -> ConnectPoint:
        stored = self.stored_id()
        transcript = read_transcript(self._workspace, stored)
        match read_conversation_end(self._turns.read().cut, transcript):
            case Cleared():
                # The id first: an end of the engine in between must not leave it without its cut.
                self._path.unlink(missing_ok=True)
                self._turns.drop_cut()
                return ConnectPoint(None, None, read_transcript(self._workspace, None))
            case EndsAt(entry=entry):
                return ConnectPoint(stored, entry, transcript)
            case AsItStands(is_cut_spent=is_cut_spent):
                if is_cut_spent:
                    self._turns.drop_cut()
                return ConnectPoint(stored, None, transcript)

    def _end(self) -> None:
        self._path.unlink(missing_ok=True)
        # Before the turns: a record whose turn has no line reads as a rewind that was done.
        self._rewind_record.remove()
        self._turns.empty()
