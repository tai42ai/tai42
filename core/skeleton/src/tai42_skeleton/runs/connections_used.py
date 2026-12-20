"""The connections a running dispatch used, noted on its run's row and on its own nested call's entry.

A dispatch's own resolution and a managed request it makes note through the one seam here: the
outermost dispatch running in the context records each, nested dispatches' included, and the
innermost nested call records the ones it used itself. Outside any dispatch nothing is noted.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from tai42_contract.connectors.models import ResolvedConnection

_ROW_NOTE: ContextVar[Callable[[ResolvedConnection], None] | None] = ContextVar("tai42_note_connection", default=None)
_CALL_NOTE: ContextVar[Callable[[ResolvedConnection], None] | None] = ContextVar(
    "tai42_note_call_connection", default=None
)


@contextmanager
def noting_connections(note: Callable[[ResolvedConnection], None] | None) -> Iterator[None]:
    """Make ``note`` the record of every connection used inside the ``with`` body; ``None`` where no row takes them."""
    token = _ROW_NOTE.set(note)
    try:
        yield
    finally:
        _ROW_NOTE.reset(token)


class CallConnection:
    """The connection one nested call used: the first one noted."""

    def __init__(self) -> None:
        """Start with none noted."""
        self.record: dict[str, Any] | None = None

    def note(self, connection: ResolvedConnection) -> None:
        """Note a connection the call used."""
        if self.record is None:
            self.record = connection_used_record(connection)


@contextmanager
def noting_call_connection() -> Iterator[CallConnection]:
    """Note the connection the body's one nested call uses itself, never one a call inside it uses."""
    used = CallConnection()
    token = _CALL_NOTE.set(used.note)
    try:
        yield used
    finally:
        _CALL_NOTE.reset(token)


def connection_used_record(connection: ResolvedConnection) -> dict[str, Any]:
    """The stored record of a connection a dispatch or a turn acted as: its id and whether it is the shared one."""
    return {"connection_id": connection.id, "shared": connection.shared}


def note_connection_used(connection: ResolvedConnection) -> None:
    """Record ``connection`` as used by the running run and by its innermost nested call; a no-op outside both."""
    for note in (_ROW_NOTE.get(), _CALL_NOTE.get()):
        if note is not None:
            note(connection)


__all__ = [
    "CallConnection",
    "connection_used_record",
    "note_connection_used",
    "noting_call_connection",
    "noting_connections",
]
