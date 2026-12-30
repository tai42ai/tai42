"""A failure's text as a store holds it: always recorded, each character Postgres or Redis refuses replaced."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# A text and a ``jsonb`` string of Postgres refuse these characters.
REFUSED_CHARACTER = re.compile("[\x00\ud800-\udfff]")


def failure_text(text: str) -> str:
    """A failure's ``text`` as it is stored: each NUL and each lone surrogate replaced by U+FFFD."""
    return REFUSED_CHARACTER.sub("\ufffd", text)


def _own_text(error: BaseException) -> str:
    """``error``'s own text; empty, and logged, where its text method raises or returns none."""
    try:
        return str(error)
    except Exception:
        # The record must never replace the error it records.
        logger.warning("the text of a %s cannot be read", type(error).__name__, exc_info=True)
        return ""


def error_text(error: BaseException) -> str:
    """The text ``error`` is recorded by: its own, or its type's name where it gives none, as it is stored."""
    return failure_text(_own_text(error) or type(error).__name__)


def named_error_text(error: BaseException) -> str:
    """The name of ``error``'s type and its text, the name alone where it gives none, as a failure's text is stored."""
    name, text = type(error).__name__, _own_text(error)
    return failure_text(f"{name}: {text}" if text else name)


__all__ = ["REFUSED_CHARACTER", "error_text", "failure_text", "named_error_text"]
