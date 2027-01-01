"""What a person is told of an answer that was refused, one rule for every surface that tells it."""

from __future__ import annotations

from tai42_contract.conversations.reply_texts import ResolvedReplyTexts


def refusal_reason(replies: ResolvedReplyTexts, reason: str | None, *, closed: bool) -> str:
    """Why an answer was refused: ``reason``, else the conversation's own words for a refusal that names none.

    ``closed`` says the question takes no further answer.
    """
    return reason or replies.text("no_reason_final" if closed else "no_reason_retry")


def refused_answer_text(replies: ResolvedReplyTexts, reason: str | None, *, closed: bool) -> str:
    """The sentence a person reads for a refused answer, its :func:`refusal_reason` in it."""
    code = "answer_rejected_final" if closed else "answer_rejected"
    return replies.text(code, reason=refusal_reason(replies, reason, closed=closed))


__all__ = ["refusal_reason", "refused_answer_text"]
