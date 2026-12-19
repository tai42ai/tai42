"""The nested calls of a run: one entry per call, collected in memory and written on the run's row.

A nested dispatch opens no row of its own. Whoever holds the row arms :func:`collecting_nested_calls` around the
dispatch it records; every nested dispatch inside it, at any depth, adds its entry to that one list as it ends.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from pydantic_core import PydanticSerializationError, to_jsonable_python
from tai42_contract.secrets import mask_secrets

logger = logging.getLogger(__name__)

# One shared list: a task created inside the armed block runs on a copy of the context and adds to the same list.
_nested_calls: ContextVar[list[dict[str, Any]] | None] = ContextVar("tai42_nested_calls", default=None)


@contextmanager
def collecting_nested_calls() -> Iterator[list[dict[str, Any]]]:
    """Collect the entry of every nested call the body makes, at every depth, in the order they end."""
    entries: list[dict[str, Any]] = []
    token = _nested_calls.set(entries)
    try:
        yield entries
    finally:
        _nested_calls.reset(token)


def open_nested_calls() -> list[dict[str, Any]] | None:
    """The entries of the recorded run this code runs inside; ``None`` where no run collects them."""
    return _nested_calls.get()


# Armed by an engine around the one dispatch its call makes: that dispatch takes the id and disarms it for the
# dispatches inside it.
_engine_call_id: ContextVar[str | None] = ContextVar("tai42_engine_call_id", default=None)


@contextmanager
def engine_call(call_id: str | None) -> Iterator[None]:
    """Make ``call_id``, the engine's own id of its call, the id of the body's one dispatch."""
    token = _engine_call_id.set(call_id)
    try:
        yield
    finally:
        _engine_call_id.reset(token)


@contextmanager
def taking_engine_call_id() -> Iterator[str | None]:
    """The engine's id of the dispatch the body is, hidden from the dispatches inside it."""
    call_id = _engine_call_id.get()
    token = _engine_call_id.set(None)
    try:
        yield call_id
    finally:
        _engine_call_id.reset(token)


def _json_value(value: Any) -> Any:
    """``value`` as JSON: a secret as its placeholder, an object JSON does not render as its text."""
    try:
        return to_jsonable_python(value)
    except PydanticSerializationError:
        return to_jsonable_python(mask_secrets(value), fallback=str)


def arguments_digest(arguments: Mapping[str, Any]) -> str:
    """The digest a call's entry names its arguments by."""
    return hashlib.sha256(json.dumps(_json_value(arguments), sort_keys=True).encode()).hexdigest()


def _row_value(value: Any) -> Any:
    """``value`` as the row's JSON column holds it; raises ``ValueError`` for a value the column refuses.

    The column refuses a number that is not finite, a lone surrogate and a NUL character.
    """
    held = _json_value(value)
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


def _recordable[V](name: str, part: str, encode: Callable[[V], Any], value: V) -> dict[str, Any]:
    """``part`` of nested call ``name``'s entry, ``value`` encoded; left out, and logged, where it cannot be."""
    try:
        return {part: encode(value)}
    except Exception:
        # The record must never fail the run it records.
        logger.warning("runs-index: the %s of nested call %r cannot be recorded", part, name, exc_info=True)
        return {}


def recorded_digest(name: str, arguments: Mapping[str, Any]) -> str | None:
    """The digest of nested call ``name``'s ``arguments``; ``None``, and logged, where they cannot be encoded."""
    return _recordable(name, "arguments_digest", arguments_digest, arguments).get("arguments_digest")


def recorded_result(name: str, result: Any, value_of: Callable[[Any], Any]) -> dict[str, Any]:
    """The outcome of nested call ``name`` that answered ``result``, recorded as the value ``value_of`` reads of it.

    A result the row cannot hold is left out.
    """
    return {"ok": True, **_recordable(name, "result", lambda given: _row_value(value_of(given)), result)}


def _error_text(error: BaseException) -> Any:
    return _row_value(str(error) or type(error).__name__)


def recorded_error(name: str, error: BaseException) -> dict[str, Any]:
    """The outcome of nested call ``name`` that raised ``error``: its text, its type's name where it has none."""
    return {"ok": False, **_recordable(name, "error", _error_text, error)}


def nested_call_entry(
    *,
    call_id: str | None,
    name: str,
    arguments_digest: str | None,
    outcome: Mapping[str, Any],
    attempts: list[dict[str, Any]],
    cost_usd: float | None,
    connection: dict[str, Any] | None,
) -> dict[str, Any]:
    """The entry of one nested call on its run's row.

    ``call_id`` is the engine's own id of the call, ``None`` where no engine made it; ``outcome`` its ``ok`` beside
    its ``result`` or its ``error``; ``cost_usd`` what the call cost, the calls inside it included; ``connection``
    the one it used itself.
    """
    return {
        "call_id": call_id,
        "name": name,
        "arguments_digest": arguments_digest,
        **outcome,
        "attempts": attempts,
        "cost_usd": cost_usd,
        "connection": connection,
    }


__all__ = [
    "arguments_digest",
    "collecting_nested_calls",
    "engine_call",
    "nested_call_entry",
    "open_nested_calls",
    "recorded_digest",
    "recorded_error",
    "recorded_result",
    "taking_engine_call_id",
]
