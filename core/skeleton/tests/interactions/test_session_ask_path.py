"""Inside a session the machinery's ``ask`` is the session's: addressed to the owner, its run words not read."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import AskAnswer

from tai42_skeleton.interactions import helper
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.interactions.session_ask import AnsweredAddress, session_asker


class _Asker:
    """A session's asker that keeps every ask it is handed and answers ``"ok"``."""

    session_id = "session-1"
    owner = "alice"

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []

    async def answered_address(self) -> AnsweredAddress | None:
        return None

    async def ask(
        self, shape: AskShape, *, answer_format: str, schema: Any, verifier: Any, expiry_at: datetime | None
    ) -> AskAnswer:
        self.asked.append({"shape": shape, "answer_format": answer_format, "schema": schema, "expiry_at": expiry_at})
        return AskAnswer(answer="ok", reply_to=None, params=None)


_REFUSAL = "an ask inside a session is addressed to the session's owner through the session's door: {} is not read here"


_ELSEWHERE: dict[str, Callable[[], Awaitable[Any]]] = {
    "audience": lambda: helper.ask("go on?", audience="bob"),
    "channel": lambda: helper.ask("go on?", channel="chat-line"),
    "recipient": lambda: helper.ask("go on?", recipient="+15550100"),
}


@pytest.mark.parametrize("argument", sorted(_ELSEWHERE))
async def test_an_argument_addressing_the_ask_elsewhere_is_refused(argument: str) -> None:
    asker = _Asker()
    with session_asker(asker), pytest.raises(ValueError, match=f"^{_REFUSAL.format(argument)}$"):
        await _ELSEWHERE[argument]()
    assert asker.asked == []


async def test_the_owner_as_audience_is_the_session_s_ask() -> None:
    asker = _Asker()
    with session_asker(asker):
        answered = await helper.ask("go on?", audience="alice")
    assert answered == AskAnswer(answer="ok", reply_to=None, params=None)
    assert len(asker.asked) == 1


async def test_a_run_s_words_are_not_read_and_the_call_waits_for_the_answer() -> None:
    asker = _Asker()
    with session_asker(asker):
        answered = await helper.ask(
            "",
            answer_format="free",
            mode="async",
            to="caller",
            on_expiry="kill",
            payload={"intent": "approve", "amount": 3},
        )
    assert answered == AskAnswer(answer="ok", reply_to=None, params=None)
    (asked,) = asker.asked
    assert asked["answer_format"] == "free"
    assert asked["shape"].payload == {"intent": "approve", "amount": 3}
    assert asked["expiry_at"] is None


async def test_a_timeout_is_read_as_the_ask_s_expiry() -> None:
    asker = _Asker()
    before = datetime.now(UTC)
    with session_asker(asker):
        await helper.ask("go on?", timeout=120)
    (asked,) = asker.asked
    assert before + timedelta(seconds=120) <= asked["expiry_at"] <= datetime.now(UTC) + timedelta(seconds=120)


async def test_an_expiry_is_handed_as_given() -> None:
    asker = _Asker()
    expiry_at = datetime.now(UTC) + timedelta(hours=2)
    with session_asker(asker):
        await helper.ask("go on?", expiry_at=expiry_at, mode="async")
    assert asker.asked[0]["expiry_at"] == expiry_at
