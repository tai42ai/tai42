"""An input's turn taken up after a lost holder: the kind is handed the input's text as recorded and no attachment.

Nothing of the input is resolved or placed in the sandbox, its media are not read, and nothing is written: its files
were placed at the turn's start.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedInput
from tai42_contract.interactions import MediaKind, MediaNotFoundError

from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.sessions.actor import inbox, turns
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.turns import hold_input_turn, launch_turn
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.turn_rows import TurnStart

from .conftest import held_session


class _Kind:
    """A kind recording the input each ``turn`` is handed."""

    def __init__(self) -> None:
        self.handed: list[ResolvedInput] = []

    def turn(self, rt: Any, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        self.handed.append(turn_input)
        return self._nothing()

    async def _nothing(self) -> AsyncIterator[Any]:
        return
        yield  # pragma: no cover - makes this a generator


class _Sandbox:
    """A sandbox recording every file placed in it."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def put_file(self, path: str, data: bytes) -> None:
        self.files[path] = data


class _TakeUp:
    """A lost holder's input turn 3, its input ``text`` with ``m1``, and what its take-up loaded and wrote.

    ``load`` answers each read of a media record.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, text: str | None, load: Any) -> None:
        self.row = InputRecord("in-1", "s-1", datetime.now(UTC), text, ["m1"], "api", None, None, 3)
        self.kind = _Kind()
        self.sandbox = _Sandbox()
        self.loaded: list[str] = []
        self.written: list[str] = []
        record = SimpleNamespace(owner="usr-alice")
        self.holder = Holder(
            held_session(Hold("t-1"), kind=self.kind, record=record, sandbox=self.sandbox), continued=True
        )

        async def input_of_turn(session_id: str, number: int) -> InputRecord:
            return self.row

        async def taken_command(session_id: str, input_id: str) -> int:
            return 11

        async def start(session_id: str, number: int) -> TurnStart:
            return TurnStart("usr-alice", datetime.now(UTC))

        async def nothing_to_resend(*args: Any) -> None:
            return None

        async def load_served_media(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
            self.loaded.append(media_id)
            return await load(media_id)

        async def no_logged_usage(session_id: str, number: int) -> None:
            return None

        async def run_turn(
            holder: Holder, turn: Any, opened: Callable[[], Awaitable[ResolvedInput | None]], usage: Any
        ) -> None:
            resolved = await opened()
            assert resolved is not None
            async for _ in holder.held.kind.turn(holder.runtime, resolved):
                pass

        async def no_logged_failure(session_id: str, number: int) -> None:
            return None

        async def write_turn_failure(holder: Holder, turn: Any, code: str, message: str) -> None:
            self.written.append(code)

        async def end_turn(holder: Holder, turn: Any, **ending: Any) -> None:
            self.written.append("turn.ended")

        monkeypatch.setattr(turns, "input_of_turn", input_of_turn)
        monkeypatch.setattr(turns, "_taken_command_of", taken_command)
        monkeypatch.setattr(turns, "turn_start", start)
        monkeypatch.setattr(turns, "resend_resumed_finals", nothing_to_resend)
        monkeypatch.setattr(inbox, "load_served_media", load_served_media)
        monkeypatch.setattr(turns, "logged_usage", no_logged_usage)
        monkeypatch.setattr(turns, "_run_turn", run_turn)
        monkeypatch.setattr(turns, "logged_failure", no_logged_failure)
        monkeypatch.setattr(turns, "write_turn_failure", write_turn_failure)
        monkeypatch.setattr(turns, "end_turn", end_turn)

    async def taken_up(self) -> None:
        """Take turn 3 up and read its events to their end."""
        held_input = await hold_input_turn(self.holder, 3)
        turn = self.holder.held.turn
        assert turn is not None
        await launch_turn(self.holder, turn, held_input)
        assert turn.task is not None
        await turn.task

    def handed(self) -> list[tuple[int, str | None, list[Any]]]:
        """Each input the kind was handed, as its turn, its text and its attachments."""
        return [(handed.turn, handed.text, list(handed.attachments)) for handed in self.kind.handed]


async def _stored(media_id: str) -> ServedMediaRecord:
    return ServedMediaRecord(mime="image/png", data=b"png", kind=MediaKind.IMAGE, filename="photo.png", expires_in=60)


async def _removed(media_id: str) -> ServedMediaRecord:
    raise MediaNotFoundError("stored media not found")


@pytest.mark.parametrize("text", [None, "look"], ids=["files only", "text and files"])
async def test_the_taken_up_turn_is_handed_the_input_s_recorded_text_and_nothing_is_resolved_or_placed(
    monkeypatch: pytest.MonkeyPatch, text: str | None
) -> None:
    take_up = _TakeUp(monkeypatch, text, _stored)

    await take_up.taken_up()

    assert take_up.handed() == [(3, text, [])]
    assert take_up.loaded == []
    assert take_up.sandbox.files == {}
    assert take_up.written == []


async def test_a_take_up_whose_media_was_removed_since_the_turn_s_start_reads_the_turn_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    take_up = _TakeUp(monkeypatch, "look", _removed)

    await take_up.taken_up()

    assert take_up.handed() == [(3, "look", [])]
    assert take_up.written == []
