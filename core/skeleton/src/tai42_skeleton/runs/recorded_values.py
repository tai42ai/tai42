"""A value and a failure's text as a store holds them, so a record never fails what it records.

A value Postgres refuses is left out and logged; a failure's text is always recorded, each character Postgres or
Redis refuses replaced.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from pydantic_core import PydanticSerializationError, to_jsonable_python
from tai42_contract.secrets import mask_secrets

logger = logging.getLogger(__name__)

# A text and a JSON string of Postgres refuse these characters.
_REFUSED_CHARACTER = re.compile("[\x00\ud800-\udfff]")


def json_value(value: Any) -> Any:
    """``value`` as JSON: a secret as its placeholder, an object JSON does not render as its text."""
    try:
        return to_jsonable_python(value)
    except PydanticSerializationError:
        return to_jsonable_python(mask_secrets(value), fallback=str)


def row_value(value: Any) -> Any:
    """``value`` as the row's columns hold it; raises ``ValueError`` for a value they refuse.

    They refuse a number that is not finite, a lone surrogate and a NUL character.
    """
    held = json_value(value)
    text = json.dumps(held, ensure_ascii=False, allow_nan=False)
    text.encode()
    if "\\u0000" in text and _holds_nul(held):
        raise ValueError("a NUL character is not stored")
    return held


def _holds_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_holds_nul(key) or _holds_nul(item) for key, item in value.items())
    return isinstance(value, list) and any(_holds_nul(item) for item in value)


def recordable[V](owner: str, part: str, encode: Callable[[V], Any], value: V) -> dict[str, Any]:
    """``part`` of the record of ``owner``, ``value`` encoded; left out, and logged, where it cannot be."""
    try:
        return {part: encode(value)}
    except Exception:
        # The record must never fail the run it records.
        logger.warning("the %s of %s cannot be recorded", part, owner, exc_info=True)
        return {}


def failure_text(text: str) -> str:
    """A failure's ``text`` as it is stored: each NUL and each lone surrogate replaced by U+FFFD."""
    return _REFUSED_CHARACTER.sub("\ufffd", text)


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


__all__ = ["error_text", "failure_text", "json_value", "named_error_text", "recordable", "row_value"]
