"""An input's turn taken up after a lost holder hands the kind the input as the turn's start resolved it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedAttachment, ResolvedInput
from tai42_contract.interactions.models.media import MediaKind
from tai42_contract.sessions import SessionInput

from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.held import HeldSession, Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.turns import hold_input_turn, launch_input_turn
from tai42_skeleton.sessions.inputs import InputRecord

from .conftest import held_session

_ATTACHMENT = ResolvedAttachment(path=".inbox/3/photo.png", media_type="image/png", kind=MediaKind.IMAGE)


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


@pytest.mark.parametrize("text", [None, "look"], ids=["files only", "text and files"])
async def test_the_taken_up_turn_is_handed_its_input_s_text_and_attachments(
    monkeypatch: pytest.MonkeyPatch, text: str | None
) -> None:
    row = InputRecord("in-1", "s-1", datetime.now(UTC), text, ["m1"], "api", None, None, 3)
    resolved: list[tuple[int, SessionInput]] = []

    async def input_of_turn(session_id: str, number: int) -> InputRecord:
        return row

    async def taken_command(session_id: str, input_id: str) -> int:
        return 11

    async def nothing_to_resend(*args: Any) -> None:
        return None

    async def resolve_attachments(held: HeldSession, number: int, body: SessionInput) -> ResolvedInput:
        resolved.append((number, body))
        return ResolvedInput(turn=number, text=body.text, attachments=[_ATTACHMENT])

    async def run_turn(holder: Holder, turn: Any, events: AsyncIterator[Any]) -> None:
        async for _ in events:
            pass

    monkeypatch.setattr(turns, "input_of_turn", input_of_turn)
    monkeypatch.setattr(turns, "_taken_command_of", taken_command)
    monkeypatch.setattr(turns, "resend_resumed_finals", nothing_to_resend)
    monkeypatch.setattr(turns, "resolve_attachments", resolve_attachments)
    monkeypatch.setattr(turns, "_run_turn", run_turn)
    kind = _Kind()
    holder = Holder(held_session(Hold("t-1"), kind=kind, record=SimpleNamespace(owner="usr-alice")), continued=True)

    held_input = await hold_input_turn(holder, 3)
    turn = holder.held.turn
    assert turn is not None
    await launch_input_turn(holder, turn, held_input)

    assert resolved == [(3, SessionInput(text=text, attachments=["m1"]))]
    assert kind.handed == [ResolvedInput(turn=3, text=text, attachments=[_ATTACHMENT])]
