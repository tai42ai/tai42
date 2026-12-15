"""One engine home with its conversation, over a scripted Claude Code and a scripted transcript."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from tai42_agents.claude_code.engine.conversation import Connected, ConnectPoint, Conversation
from tai42_agents.claude_code.engine.protocol import FrameError
from tai42_agents.claude_code.engine.rewind_record import RewindRecord
from tai42_agents.claude_code.engine.turns_ledger import TurnsLedger

from . import _claude_sdk_fake
from ._claude_sdk_fake import ScriptedClaude
from ._claude_sdk_frames import Frame
from ._claude_transcript_fake import ScriptedTranscript
from ._session_home import enter_session_home

#: The lines of each file of an engine home, by its name.
Files = dict[str, list[str]]


class ConversationHome:
    """The owners of an engine home's files, made anew by ``next_life`` as an engine's start makes them."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine_home = enter_session_home(root / "home", monkeypatch)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.claude = ScriptedClaude()
        self.script = ScriptedTranscript(self.workspace)
        self.next_life()

    def next_life(self) -> None:
        self.turns = TurnsLedger(self.engine_home)
        self.record = RewindRecord(self.engine_home)
        self.conversation = Conversation(
            engine_home=self.engine_home, workspace=self.workspace, turns=self.turns, rewind_record=self.record
        )

    def client(self, point: ConnectPoint) -> ClaudeSDKClient:
        options = ClaudeAgentOptions(resume=point.resume, resume_session_at=point.resume_session_at)
        return self.claude.client(options)

    def connect(self, *played: Frame) -> tuple[ConnectPoint, list[Files]]:
        """One connect between turns, ended once the conversation has read the messages of the frames played.

        Returns what it went on from, and the files after each message.
        """
        return asyncio.run(self._follow(self.conversation.connect(self.client), played))

    def connect_in_turn(self, report: Callable[[FrameError], None], *played: Frame) -> tuple[ConnectPoint, list[Files]]:
        """``connect``, in a turn."""
        return asyncio.run(self._follow(self.conversation.connect_in_turn(self.client, report), played))

    async def _follow(
        self, connecting: Awaitable[Connected], played: tuple[Frame, ...]
    ) -> tuple[ConnectPoint, list[Files]]:
        connected = await connecting
        self.claude.play(*played)
        messages = connected.client.receive_messages()
        files = []
        for _ in played:
            self.conversation.read_message(await anext(messages))
            files.append(self.files())
        await connected.client.disconnect()
        return connected.point, files

    def connects(self) -> list[tuple[str | None, str | None]]:
        """The ``resume`` and the ``resume_session_at`` of each connect so far."""
        acts = [act for act in self.claude.acts if isinstance(act, _claude_sdk_fake.Connected)]
        return [(act.options.resume, act.options.resume_session_at) for act in acts]

    # --- The files --------------------------------------------------------------------------

    def hold(self, name: str, *lines: str) -> None:
        (self.engine_home / name).write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def files(self) -> Files:
        return {path.name: path.read_text(encoding="utf-8").splitlines() for path in self.engine_home.iterdir()}

    def store_scripted_id(self) -> str:
        self.hold("sdk-session-id", self.script.conversation_id)
        return self.script.conversation_id

    def run_turn(self, turn: int) -> tuple[str, str]:
        """A turn in the ledger and the transcript: the uuids of its message and of its last entry."""
        message = self.script.user(f"message {turn}", uuid=str(uuid4()))
        self.turns.record_sent_turn(turn, message)
        self.script.assistant(f"reply {turn}")
        return message, self.script.attachment("prompt_snapshot")
