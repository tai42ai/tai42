"""A session ask's end is read off who resolved it, never off the value; a bridge call's ask returns or raises it."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskWithdrawn
from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue

from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.continuation_dispatch import CANCEL_ANSWERED_BY, EXPIRY_ANSWERED_BY
from tai42_skeleton.sessions.actor.ask_ends import answer_outcome
from tai42_skeleton.sessions.actor.asks import call_answer

_ANSWER = {"answer": "withdrawn", "reply_to": None, "params": None}


def test_the_expiry_provenance_is_the_expiry() -> None:
    assert answer_outcome(_ANSWER, EXPIRY_ANSWERED_BY) == AskExpired()


def test_the_cancel_provenance_is_the_withdrawal_cancelled() -> None:
    assert answer_outcome(_ANSWER, CANCEL_ANSWERED_BY) == AskWithdrawn(cause="cancelled")


@pytest.mark.parametrize("value", ["withdrawn", "__expired__", {"outcome": "expired"}, None])
def test_a_person_s_answer_of_any_value_is_an_answer(value: object) -> None:
    outcome = answer_outcome({"answer": value, "reply_to": None, "params": None}, "alice")
    assert outcome == AskAnswered(answer=AskAnswer(answer=value, reply_to=None, params=None))


def test_a_bridge_call_s_answered_ask_returns_the_answer() -> None:
    answered = AskAnswered(answer=AskAnswer(answer=3, reply_to=None, params=None))
    assert call_answer("a1", answered, 60, sensitive=False) == AskAnswer(answer=3, reply_to=None, params=None)


def test_a_bridge_call_s_sensitive_ask_returns_the_answer_wrapped() -> None:
    answered = AskAnswered(answer=AskAnswer(answer="s3cr3t", reply_to=None, params={"k": "v"}))
    returned = call_answer("a1", answered, 60, sensitive=True)
    assert isinstance(returned.answer, SecretValue)
    assert returned.answer.reveal() == "s3cr3t"
    assert returned.params == {"k": "v"}


def test_a_bridge_call_s_expired_ask_fails_with_the_machinery_s_timeout_text() -> None:
    with pytest.raises(InteractionTimeoutError, match=r"^ask timed out after 60s with no answer \(interaction a1\)$"):
        call_answer("a1", AskExpired(), 60, sensitive=False)


def test_a_bridge_call_s_withdrawn_ask_fails_with_the_withdrawal() -> None:
    with pytest.raises(ToolError, match=r"^ask a1 was withdrawn \(cancelled\)$"):
        call_answer("a1", AskWithdrawn(cause="cancelled"), 60, sensitive=False)
