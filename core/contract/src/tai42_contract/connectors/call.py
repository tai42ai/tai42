"""The connection a tool call receives: the resolved connection of its item's connector, scoped to the one call.

The platform resolves it at the call, after the gate, for the acting principal, and binds it for the
call alone; the tool hands it to its client as an argument of the client call. It is never read
from the process environment, which a worker shares between principals.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.connectors.models import ResolvedConnection

_CALL_CONNECTION: ContextVar[ResolvedConnection | None] = ContextVar("tai42_call_connection", default=None)


class NoCallConnectionError(LookupError):
    """A tool read its call's connection where none is bound: its item declares no connector."""


def call_connection() -> ResolvedConnection:
    """The connection bound to the running tool call; raises :class:`NoCallConnectionError` where none is."""
    resolved = _CALL_CONNECTION.get()
    if resolved is None:
        raise NoCallConnectionError("no connection is bound to this call: the tool's item declares no connector")
    return resolved


@contextmanager
def bound_call_connection(resolved: ResolvedConnection | None) -> Generator[None]:
    """Bind ``resolved`` as the running call's connection for the ``with`` body; ``None`` binds none."""
    token = _CALL_CONNECTION.set(resolved)
    try:
        yield
    finally:
        _CALL_CONNECTION.reset(token)


__all__ = ["NoCallConnectionError", "bound_call_connection", "call_connection"]
