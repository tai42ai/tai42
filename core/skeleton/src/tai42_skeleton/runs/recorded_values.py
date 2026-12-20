"""A value and a failure's text as a store holds them, so a record never fails what it records.

A value Postgres refuses is left out and logged; a failure's text is always recorded, each character Postgres or
Redis refuses replaced.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic_core import PydanticSerializationError, to_json, to_jsonable_python
from tai42_contract.secrets import mask_secrets

logger = logging.getLogger(__name__)

# A text and a JSON string of Postgres refuse these characters.
_REFUSED_CHARACTER = re.compile("[\x00\ud800-\udfff]")

# How an encode spells a number that is not finite and a NUL character; a text may hold the same spelling.
_MAYBE_REFUSED = (b"NaN", b"Infinity", b"\\u0000")


def json_value(value: Any) -> Any:
    """``value`` as JSON: a secret as its placeholder, an object JSON does not render as its text."""
    try:
        return to_jsonable_python(value)
    except PydanticSerializationError:
        return to_jsonable_python(mask_secrets(value), fallback=str)


@dataclass(frozen=True, slots=True)
class RowJson:
    """A value as the JSON a row's column takes, encoded once and written as it is."""

    encoded: bytes


def _row_json(held: Any) -> bytes:
    """JSON value ``held`` as the JSON of the row's columns; raises ``ValueError`` for a value they refuse.

    They refuse a number that is not finite, a lone surrogate and a NUL character.
    """
    text = json.dumps(held, ensure_ascii=False, allow_nan=False)
    encoded = text.encode()
    if "\\u0000" in text and _holds_nul(held):
        raise ValueError("a NUL character is not stored")
    return encoded


def row_json(value: Any) -> RowJson:
    """A run's ``value`` as the JSON the row's columns take; raises ``ValueError`` for a value they refuse.

    ``value`` is JSON but for the secrets and the objects it holds. One encode decides a value it takes and spells
    without a refused number or character: it renders what :func:`json_value` renders and refuses a lone surrogate.
    Any other value is rendered by :func:`json_value` first.
    """
    try:
        encoded = to_json(value)
    except PydanticSerializationError:
        return RowJson(_row_json(json_value(value)))
    if any(spelling in encoded for spelling in _MAYBE_REFUSED):
        return RowJson(_row_json(json_value(value)))
    return RowJson(encoded)


def row_value(value: Any) -> Any:
    """``value`` as the row's columns hold it; raises ``ValueError`` for a value they refuse."""
    held = json_value(value)
    _row_json(held)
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


__all__ = [
    "RowJson",
    "error_text",
    "failure_text",
    "json_value",
    "named_error_text",
    "recordable",
    "row_json",
    "row_value",
]
