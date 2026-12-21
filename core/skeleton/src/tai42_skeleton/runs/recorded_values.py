"""A value and a failure's text as a store holds them, so a record never fails what it records.

A value its column or its reader refuses is left out and logged; a failure's text is always recorded, each character
Postgres or Redis refuses replaced.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic_core import PydanticSerializationError, to_jsonable_python
from tai42_contract.secrets import mask_secrets

logger = logging.getLogger(__name__)

# A text and a ``jsonb`` string of Postgres refuse these characters.
_REFUSED_CHARACTER = re.compile("[\x00\ud800-\udfff]")

# A JSON reader on the wire parses 200 levels, and the envelope of the door that lists the value takes some of them.
_DEEPEST_RECORDED = 180


def json_value(value: Any) -> Any:
    """``value`` as JSON: a secret as its placeholder, an object JSON does not render as its text."""
    try:
        return to_jsonable_python(value)
    except PydanticSerializationError:
        return to_jsonable_python(mask_secrets(value), fallback=str)


@dataclass(frozen=True, slots=True)
class RowJson:
    """A value as the JSON a ``json`` column takes, encoded once and written as it is."""

    encoded: bytes


def _nested_past(value: Any, levels: int) -> bool:
    """Whether a dict, list or tuple of ``value``, itself counted, lies deeper than ``levels``."""
    level = [value] if isinstance(value, (dict, list, tuple)) else []
    for _ in range(levels):
        if not level:
            return False
        level = [
            item
            for holder in level
            for item in (holder.values() if isinstance(holder, dict) else holder)
            if isinstance(item, (dict, list, tuple))
        ]
    return bool(level)


def _encoded(value: Any) -> bytes:
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    # Counted once the encode has refused a value that holds itself, whose levels have no end.
    if _nested_past(value, _DEEPEST_RECORDED):
        raise ValueError(f"a value nested more than {_DEEPEST_RECORDED} levels deep is not recorded")
    return encoded


def _row_json(held: Any) -> bytes:
    """JSON value ``held`` as the JSON of a ``jsonb`` column; raises ``ValueError`` for a value it refuses.

    It refuses what :func:`row_json` refuses, and a NUL character.
    """
    encoded = _encoded(held)
    if b"\\u0000" in encoded and _holds_nul(held):
        raise ValueError("a NUL character is not stored")
    return encoded


def row_json(value: Any) -> RowJson:
    """A run's ``value`` as the JSON a ``json`` column takes, a secret or an object in it as :func:`json_value` has it.

    Raises ``ValueError`` for what the column, its reader or the wire cannot carry: a number that is not finite, an
    integer of more digits than the interpreter reads back, a lone surrogate, and a value nested more than 180 levels
    deep.
    """
    try:
        return RowJson(_encoded(value))
    except TypeError:
        return RowJson(_encoded(json_value(value)))


def row_value(value: Any) -> Any:
    """``value`` as a ``jsonb`` column holds it.

    Raises ``ValueError`` for what :func:`row_json` refuses, a value nested more than 180 levels deep among it, and for
    a NUL character.
    """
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
