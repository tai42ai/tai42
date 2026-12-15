"""What the conversation route an input answers to owes the session's turn on it, and the one carrier of it.

Before the kind runs a route-delivered input, the route's turn is opened on it: the route's state binding injects into
the input, and the thread's lines the session has not seen are read; the turn is handed them as the last act before
the kind runs. At the turn's end the route's turn is closed over the turn's value. A turn another holder takes up
resumes the route's turn from its handing. The conversations bridge carries it; the app sets the carrier when it is
built, so a route turn opened before it is set is an error.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import JsonValue
from tai42_contract.agent_kinds import UnseenLine
from tai42_contract.sessions import SessionInput


class RouteBindingError(Exception):
    """The route's state binding failed on the turn: its injections, the input they left, or its updates."""


@dataclass(frozen=True, slots=True)
class RouteTurnOpening:
    """A route-delivered input's turn: its session, the route and its record of the message, the input as written.

    ``read_queued`` reads the ids of the route's records of the messages whose inputs wait untaken on the session's
    queue.
    """

    session_id: str
    route_name: str
    message_id: str
    body: SessionInput
    read_queued: Callable[[], Awaitable[frozenset[str]]]


@dataclass(frozen=True, slots=True)
class RouteTurnResuming:
    """A route-delivered input's turn another holder takes up: its session and the route's record of the message."""

    session_id: str
    route_name: str
    message_id: str


class RouteTurn(Protocol):
    """A route's turn open around a session's turn, until :meth:`close` ends it."""

    async def close(self, value: JsonValue | None, reply_ids: Sequence[str]) -> None:
        """End the route's turn: ``value`` the turn's on a clean end, ``None`` on any other; ``reply_ids`` its replies.

        A failed update raises :class:`RouteBindingError`.
        """
        ...


class OpenedRouteTurn(RouteTurn, Protocol):
    """A route's turn opened on a session's turn: the input its binding left and the lines the session is owed."""

    @property
    def input(self) -> SessionInput:
        """The input as the route's binding left it."""
        ...

    @property
    def unseen(self) -> list[UnseenLine]:
        """The thread's lines the session has not seen, oldest first."""
        ...

    async def hand(self) -> None:
        """Record that the session's turn is handed the message and the lines; the last act before the kind runs."""
        ...


class RouteTurnHooks(Protocol):
    """The route's side of a session's turn on a route-delivered input."""

    async def open(self, opening: RouteTurnOpening) -> OpenedRouteTurn:
        """Open the route's turn; a binding's failure raises :class:`RouteBindingError`, any other failure as it is."""
        ...

    async def resume(self, resuming: RouteTurnResuming) -> RouteTurn:
        """Open again the route's turn its handing recorded, for the turn's end; a message never handed raises."""
        ...

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """Settle, on its ``reply_ids``, what the turn on ``message_id``'s message held for its reply's outcome.

        The end of a turn whose route's turn no holder holds open: its holder was lost.
        """
        ...

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of the message whose turn's kind is not known to have run on it."""
        ...


_hooks: RouteTurnHooks | None = None


def set_route_turn_hooks(hooks: RouteTurnHooks) -> None:
    """Make ``hooks`` the route's side of every session's turn on a route-delivered input."""
    global _hooks
    _hooks = hooks


def route_turn_hooks() -> RouteTurnHooks:
    """The hooks the app set."""
    if _hooks is None:
        raise RuntimeError("a route-delivered input's turn has no route hooks: the app that sets them was not built")
    return _hooks


__all__ = [
    "OpenedRouteTurn",
    "RouteBindingError",
    "RouteTurn",
    "RouteTurnHooks",
    "RouteTurnOpening",
    "RouteTurnResuming",
    "route_turn_hooks",
    "set_route_turn_hooks",
]
