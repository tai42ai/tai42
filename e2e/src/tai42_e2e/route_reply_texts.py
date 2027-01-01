"""The built-in texts of a conversation route's reply catalogue, the lines a route without its own ``reply_texts``
answers its participant with."""

from __future__ import annotations

#: The built-in ``reply_texts.unavailable``: a message refused for the state of its session, its route or its key.
UNAVAILABLE_TEXT = "This line is not available right now."

#: The built-in ``reply_texts.error``: a turn the participant sent that failed with no reply.
ERROR_ANSWER_TEXT = "Sorry, something went wrong handling your message. Please try again."

#: The built-in ``reply_texts.slow_down``: a message from an address over the turn cap.
SLOW_DOWN_TEXT = "You are sending messages faster than I can answer. Please wait a moment and try again."

#: The built-in ``reply_texts.rejected_unsupported_type``: a message refused for its content.
UNSUPPORTED_TEXT = "This content type is not supported here."

#: The built-in ``reply_texts.rejected_too_large``: a file over the size its account takes.
TOO_LARGE_TEXT = "That file is too large to accept here."

#: The built-in ``reply_texts.question_unavailable``: an act on a question that is over.
QUESTION_UNAVAILABLE_TEXT = "This question is no longer available."


def answer_rejected_text(reason: str) -> str:
    """The built-in ``reply_texts.answer_rejected``: an answer refused for ``reason`` that may be given again."""
    return f"Sorry, that didn't match what the question expects. {reason} Please try again."


def form_refused_text(fields: str) -> str:
    """The built-in ``reply_texts.form_refused``: a form sent with ``fields`` that hold no value it takes."""
    return f"Invalid submission, please check your answers. {fields}"


__all__ = [
    "ERROR_ANSWER_TEXT",
    "QUESTION_UNAVAILABLE_TEXT",
    "SLOW_DOWN_TEXT",
    "TOO_LARGE_TEXT",
    "UNAVAILABLE_TEXT",
    "UNSUPPORTED_TEXT",
    "answer_rejected_text",
    "form_refused_text",
]
