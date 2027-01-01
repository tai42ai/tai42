"""What a person is told of a refused answer: the door's reason, or the conversation's own words where it gave none."""

from __future__ import annotations

import pytest

from tai42_contract.conversations import ReplyTemplate, refusal_reason, refused_answer_text


class _Replies:
    """A conversation's replies, each drawn as its code with what fills it."""

    def text(self, code: str, **tokens: str | float) -> str:
        return " ".join([code, *(f"{name}=<{value}>" for name, value in tokens.items())])

    def template(self, code: str) -> ReplyTemplate:
        return ReplyTemplate(text=code, locale="en")


@pytest.mark.parametrize(
    ("closed", "reason", "why", "told"),
    [
        (False, "Pick one.", "Pick one.", "answer_rejected reason=<Pick one.>"),
        (True, "Pick one.", "Pick one.", "answer_rejected_final reason=<Pick one.>"),
        (False, None, "no_reason_retry", "answer_rejected reason=<no_reason_retry>"),
        (True, None, "no_reason_final", "answer_rejected_final reason=<no_reason_final>"),
        (False, "", "no_reason_retry", "answer_rejected reason=<no_reason_retry>"),
    ],
)
def test_a_refused_answer_is_told_with_its_reason_or_the_conversation_s_own(
    closed: bool, reason: str | None, why: str, told: str
):
    assert refusal_reason(_Replies(), reason, closed=closed) == why
    assert refused_answer_text(_Replies(), reason, closed=closed) == told
