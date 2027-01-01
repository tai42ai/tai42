"""What the conversation route an input answers to owes the session's turn on it, and the one carrier of it.

Before a route-delivered input's turn starts, the route's turn is opened on it: the thread's lines the session has not
seen are read, then the route's start program builds the whole input, then the route's state binding runs over it. The
opened turn starts the message's working sign by a step of its own, and the input is handed the lines as the last act
before the kind runs.
Every turn's end reaches the route, which owes the message no reply from there; an update the turn held for its
reply's outcome is settled on its replies. The conversations bridge carries it; the app sets the carrier when it is
built, so a route turn opened before it is set is an error.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from tai42_contract.media_formats import ConversionLine
from tai42_contract.sessions import SessionInput

from tai42_skeleton.sessions.input_binding import InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput


@dataclass(frozen=True, slots=True)
class RouteTurnOpening:
    """A route-delivered input's turn: its session, the route and its record of the message, the input as written.

    ``read_queued`` reads the ids of the route's records of the messages whose inputs wait untaken on the session's
    queue. ``admit_input`` admits an input the turn's input shapes as the input act admits one, claiming no media and
    admitting again none of its attachments the collection it is given holds; a refusal raises the act's
    ``BadRequestError``.
    """

    session_id: str
    route_name: str
    message_id: str
    body: SessionInput
    read_queued: Callable[[], Awaitable[frozenset[str]]]
    admit_input: Callable[[ShapedInput, Collection[str]], Awaitable[None]]


class OpenedRouteTurn(Protocol):
    """A route's turn opened on a session's turn: what it shaped and read, its working sign's start, its handing."""

    @property
    def input(self) -> ShapedInput:
        """The input the turn is handed: the lines the session is owed, the start program's input, the injections."""
        ...

    @property
    def shaped(self) -> ShapedInput | None:
        """The input the record stores as shaped: :attr:`input` where a start program or a binding shaped it."""
        ...

    @property
    def binding(self) -> InputBinding | None:
        """The route's state binding the turn runs under and its context; ``None`` on a route that carries none."""
        ...

    @property
    def route_name(self) -> str:
        """The route's name."""
        ...

    @property
    def conversions(self) -> Sequence[ConversionLine]:
        """The route's conversion lines as they stood at the opening; empty on a route that converts nothing."""
        ...

    @property
    def route_owner(self) -> str:
        """The principal that owned the route at the opening."""
        ...

    def start_sign(self) -> None:
        """Start the message's working sign, once a turn; the turn's end or its take-back ends it."""
        ...

    async def hand(self) -> None:
        """Record that the session's turn is handed the message and the lines; the last act before the kind runs."""
        ...


class RouteTurnHooks(Protocol):
    """The route's side of a session's turn on a route-delivered input."""

    async def open(self, opening: RouteTurnOpening) -> OpenedRouteTurn | None:
        """Open the route's turn; ``None`` where its start program built no input.

        A start program's failure, or an input it built the input act refuses, raises ``StartProgramError``; a
        binding's, or an input its injections left the act refuses, ``InputBindingError``; any other failure as it is.
        """
        ...

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """End the turn on ``message_id``'s message: its working sign stops and its record owes no reply.

        What the turn held for its reply's outcome is settled on its ``reply_ids``.
        """
        ...

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of a message no kind is known to have run on, its input dropped or its turn cut short.

        Its working sign stops and its record owes no reply.
        """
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
    "RouteTurnHooks",
    "RouteTurnOpening",
    "route_turn_hooks",
    "set_route_turn_hooks",
]
