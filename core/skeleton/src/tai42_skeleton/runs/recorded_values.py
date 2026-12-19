"""A value as a run's row holds it; one the row cannot hold is left out and logged, so a record never fails its run."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from pydantic_core import PydanticSerializationError, to_jsonable_python
from tai42_contract.secrets import mask_secrets

logger = logging.getLogger(__name__)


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
        logger.warning("runs-index: the %s of %s cannot be recorded", part, owner, exc_info=True)
        return {}


def _error_text(error: BaseException) -> str:
    return row_value(str(error) or type(error).__name__)


def recordable_error(owner: str, error: BaseException) -> dict[str, Any]:
    """``owner``'s ``error``: its text, its type's name where it has none; left out, and logged, where it cannot be."""
    return recordable(owner, "error", _error_text, error)


__all__ = ["json_value", "recordable", "recordable_error", "row_value"]
