"""The connections a running dispatch used, noted on its run's row.

A dispatch's own resolution and a managed request it makes note through the one seam here: the
outermost dispatch running in the context records each, nested dispatches' included, and outside any
dispatch nothing is noted.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from tai42_contract.connectors.models import ResolvedConnection

_NOTE: ContextVar[Callable[[ResolvedConnection], None] | None] = ContextVar("tai42_note_connection", default=None)


@contextmanager
def noting_connections(note: Callable[[ResolvedConnection], None]) -> Iterator[None]:
    """Make ``note`` the record of every connection used inside the ``with`` body."""
    token = _NOTE.set(note)
    try:
        yield
    finally:
        _NOTE.reset(token)


def connection_used_record(connection: ResolvedConnection) -> dict[str, Any]:
    """The stored record of a connection a dispatch or a turn acted as: its id and whether it is the shared one."""
    return {"connection_id": connection.id, "shared": connection.shared}


def note_connection_used(connection: ResolvedConnection) -> None:
    """Record ``connection`` as used by the outermost running dispatch; a no-op outside any dispatch."""
    note = _NOTE.get()
    if note is not None:
        note(connection)


__all__ = ["connection_used_record", "note_connection_used", "noting_connections"]
