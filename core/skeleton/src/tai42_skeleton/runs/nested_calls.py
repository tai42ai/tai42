"""The nested calls of a run: one entry per call, collected in memory and written beside the run's row.

A nested dispatch opens no row of its own. Whoever holds the row arms :func:`collecting_nested_calls` around the
dispatch it records; every nested dispatch inside it, at any depth, adds its entry to that one list as it ends.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from tai42_kit.utils.error_text import error_text

from tai42_skeleton.runs.recorded_values import RowJson, json_value, recordable, row_json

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


def arguments_digest(arguments: Mapping[str, Any]) -> str:
    """The digest a call's entry names its ``arguments`` by, as the call's records hold them."""
    return hashlib.sha256(json.dumps(json_value(arguments), sort_keys=True).encode()).hexdigest()


def _called(name: str) -> str:
    return f"nested call {name!r}"


def recorded_digest(name: str, arguments: Mapping[str, Any]) -> str | None:
    """The digest of ``name``'s recorded ``arguments``; ``None``, and logged, where they cannot be encoded."""
    return recordable(_called(name), "arguments_digest", arguments_digest, arguments).get("arguments_digest")


def recorded_result(name: str, result: Any) -> dict[str, Any]:
    """The outcome of nested call ``name`` that answered ``result``.

    The result is held as the JSON the entry's write sends. A result the entry cannot hold is left out.
    """
    return {"ok": True, **recordable(_called(name), "result", row_json, result)}


def recorded_error(error: BaseException) -> dict[str, Any]:
    """The outcome of a nested call that ended on ``error``: its text, its type's name where it has none."""
    return {"ok": False, "error": error_text(error)}


def nested_call_entry(
    *,
    call_id: str | None,
    name: str,
    arguments_digest: str | None,
    outcome: Mapping[str, Any],
    attempts: list[dict[str, Any]],
    cost_usd: float | None,
    connection: dict[str, Any] | None,
    principal: str | None = None,
) -> dict[str, Any]:
    """The entry of one nested call on its run's row.

    ``call_id`` is the engine's own id of the call, ``None`` where no engine made it; ``outcome`` its ``ok`` beside
    its ``result`` or its ``error``; ``cost_usd`` what the call cost, the calls inside it included; ``connection``
    the one it used itself; ``principal`` the display name of whom it ran as, given, and held, only where that is
    not the row's principal.
    """
    entry = {
        "call_id": call_id,
        "name": name,
        "arguments_digest": arguments_digest,
        **outcome,
        "attempts": attempts,
        "cost_usd": cost_usd,
        "connection": connection,
    }
    return entry if principal is None else {**entry, "principal": principal}


def _part_json(part: Any) -> bytes:
    return (part if isinstance(part, RowJson) else row_json(part)).encoded


def _pieces(entry: Mapping[str, Any]) -> Iterator[bytes]:
    yield b"{"
    for place, (name, part) in enumerate(entry.items()):
        yield b", " if place else b""
        yield _part_json(name)
        yield b": "
        yield _part_json(part)
    yield b"}"


def entry_json(entry: Mapping[str, Any]) -> bytes:
    """``entry`` as the JSON its row takes; a part held encoded goes in as it is, copied once."""
    return b"".join(_pieces(entry))


__all__ = [
    "arguments_digest",
    "collecting_nested_calls",
    "engine_call",
    "entry_json",
    "nested_call_entry",
    "open_nested_calls",
    "recorded_digest",
    "recorded_error",
    "recorded_result",
    "taking_engine_call_id",
]
