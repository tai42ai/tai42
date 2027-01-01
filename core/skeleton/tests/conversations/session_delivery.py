"""The sessions a session-kind route delivers to, faked at the hand-over, and a participant's message accepted.

The fakes record each open of a record key's session and each input delivered, with its ``reply_to`` and the door the
delivery ran under; each answers or raises as the test lines them up. Every target stands, but where the test says why
it does not.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.interactions import MediaItem
from tai42_contract.sessions import SessionInput

from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.states.context import current_state_context

from .conftest import _settle

#: The participant's address every accepted message comes from.
SENDER = "+15550002222"


class FakeSessions:
    """The sessions the turn reaches: each claim opens ``opened[i]``, each delivery answers or raises in turn."""

    def __init__(
        self,
        *,
        opened: list[Any] | None = None,
        delivered: list[Any] | None = None,
        target_gone: Exception | None = None,
    ) -> None:
        self.claims: list[tuple[str, RecordKeyClaim]] = []
        self.inputs: list[tuple[str, SessionInput, dict[str, Any] | None, str | None]] = []
        self.held: dict[str, str] = {}
        self._target_gone = target_gone
        self._opened = opened or ["s-1"]
        self._delivered = delivered or [{"input_id": "in-1", "turn": None}]

    async def assert_target_stands(self, target: object) -> None:
        if self._target_gone is not None:
            raise self._target_gone

    async def record_key_session_opened(self, agent: str, claim: RecordKeyClaim) -> str:
        self.claims.append((agent, claim))
        answer = self._opened[min(len(self.claims), len(self._opened)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def serving_session(self, claim: RecordKeyClaim, *, owner: str, agent: str) -> str | None:
        return "s-1"

    async def deliver_input(
        self,
        session_id: str,
        body: SessionInput,
        *,
        reply_to: dict[str, Any] | None = None,
        input_id: str | None = None,
        **shaping: object,
    ) -> dict[str, Any]:
        context = current_state_context()
        self.inputs.append((session_id, body, reply_to, None if context is None else context.door))
        answer = self._delivered[min(len(self.inputs), len(self._delivered)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def input_session(self, input_id: str) -> str | None:
        return self.held.get(input_id)

    async def find_input(self, input_id: str) -> Any:
        return None

    async def until_input_ended(self, session_id: str, input_id: str) -> None:
        return None


def every_target_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the hand-over find a record under every session and agent a fire names."""

    async def stands(target: object) -> None:
        return None

    monkeypatch.setattr(hand_over_module, "_assert_target_stands", stands)


def serve_sessions(monkeypatch: pytest.MonkeyPatch, sessions: FakeSessions) -> FakeSessions:
    monkeypatch.setattr(hand_over_module, "_assert_target_stands", sessions.assert_target_stands)
    monkeypatch.setattr(hand_over_module, "record_key_session_opened", sessions.record_key_session_opened)
    monkeypatch.setattr(hand_over_module, "caller", lambda: "alice")
    monkeypatch.setattr(hand_over_module, "serving_session", sessions.serving_session)
    monkeypatch.setattr(hand_over_module, "deliver_input", sessions.deliver_input)
    monkeypatch.setattr(hand_over_module, "find_input", sessions.find_input)
    monkeypatch.setattr(session_turn_module, "input_session", sessions.input_session)
    monkeypatch.setattr(session_turn_module, "until_input_ended", sessions.until_input_ended)
    return sessions


async def accept_message(text: str = "hi", *, attachments: list[MediaItem] | None = None) -> str:
    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        SENDER,
        SENDER,
        text,
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=attachments,
    )
    await _settle()
    return message_id
