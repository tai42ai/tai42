"""A route's fixed replies written in one language."""

from __future__ import annotations

from tai42_contract.conversations import LocalizedReplyText, ReplyTexts


def reply_texts_in(locale: str, **texts: str) -> ReplyTexts:
    """The catalogue whose each member of ``texts`` holds its text in ``locale`` alone."""
    return ReplyTexts.model_validate({member: LocalizedReplyText({locale: text}) for member, text in texts.items()})
