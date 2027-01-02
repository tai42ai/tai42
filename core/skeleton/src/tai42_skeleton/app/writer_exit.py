"""The writer's own exit a change holds and owes, carried from the change to the edge that answers it.

A change this worker runs holds the worker's exit from before it begins: the edge that admits it
takes the hold (:meth:`WriterExitScope.hold_exit`): the route surface for an operation or custom
route declaring ``holds_writer_exit``, the projected tool edge for such an operation, the join as
its first statement. A recycle op from another worker's roll that reaches the worker mid-change
leaves it to that change instead of ending it mid-reply, and a change that reaches the worker
after it decided to leave is refused before anything of it runs (:class:`WorkerLeavingError`), so
no change runs on a worker whose stop is under way. The config doors require the hold
(:func:`require_writer_exit_held`). A change whose roll converged with the writer needing its own
restart owes the writer's exit after the change's reply. The roll
(:func:`~tai42_skeleton.config.recycle_roll.decide_and_roll`, the one place every reload's roll
flows through) converts the change's hold into that exit and records that debt in the open
:class:`WriterExitScope`. The edge that opened the scope answers the change and then settles it
once:

* the HTTP edge (:class:`~tai42_skeleton.middleware.writer_exit.WriterExitMiddleware`) for every
  route, once the reply's last body chunk is sent;
* the projected tool edge (:mod:`~tai42_skeleton.operations.projection`) for every tool door — MCP,
  ``tai tools run``, an agent, a preset, a hook, a schedule or a submit — once the call returned
  or raised, before the call answers: the exit is the worker's graceful stop, which lets the
  in-flight call return and its reply ship;
* the join roll (:mod:`~tai42_skeleton.app.lifecycle.bus_subscription`), once its roll ended;
* the roll a bounded change handed to its member (:mod:`~tai42_skeleton.config.roll_carry`),
  once that roll ended.

A change run under a bound (a dispatched job's budget, an armed turn budget) owes no exit to its
edge: the exit waits for every other change holding the worker's exit, which the bound cannot
hold, so the change hands its whole roll, the writer's exit included, to its member, whose
carried roll settles it with no bound over it.

Settling a debt departs (:func:`~tai42_skeleton.app.graceful_exit.depart`), which owns the held
exits from then on; settling a scope that owes nothing releases its hold, and a recycle op that
reached the worker while it was held is carried out then. A scope that closes without its debt
settled — its reply was never sent, or its edge raised or was cancelled before settling —
releases the held exits and logs the debt at ERROR, so the writer is again a worker awaiting a
respawn, never one whose exit is held for good. A roll that owes the exit with no scope open
raises: no edge would ever run it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from tai42_contract.errors import UnavailableError

from tai42_skeleton.app.graceful_exit import depart

if TYPE_CHECKING:
    from tai42_skeleton.app.bus.exit_latch import ExitHold
    from tai42_skeleton.app.bus.worker_bus import WorkerBus

logger = logging.getLogger(__name__)

WRITER_EXIT_REASON = "the writer's own restart after its change's roll"
"""The reason the writer of a change leaves for, as a door that finds it already leaving reads it."""


class WorkerLeavingError(UnavailableError):
    """This worker decided to leave and begins no change; the caller retries on a worker that is not leaving.

    Raised by :meth:`WriterExitScope.hold_exit` for a change that reaches a worker after its
    decision to leave, before the change validates, persists or broadcasts anything. The HTTP
    edge answers it as ``503 {"error": …, "leaving": reason}`` and the tool edge as a
    ``ToolError`` with the same text, through the ``OperationError`` rendering both already have.
    """

    def __init__(self, reason: str, change: str) -> None:
        """Build the refusal of ``change`` on a worker leaving for ``reason``."""
        super().__init__(
            f"leaving — this worker is leaving ({reason}) and begins no change; retry shortly",
            extra={"leaving": reason},
        )
        self.reason = reason
        self.change = change


def _log_unrun_exit(why: str) -> None:
    logger.error(
        "writer exit: a change rolled the fleet and owes this writer's own restart, but %s — the exit "
        "is not run and this worker awaits a respawn",
        why,
    )


class WriterExitScope:
    """The writer's exit the changes run under one edge hold and owe, settled once by that edge.

    Open from the edge's start until it settles or closes. A change run under it holds the
    worker's exit from the change's start (:meth:`hold_exit`), unless the worker decided to leave,
    which refuses the change, so a recycle op from another worker's roll leaves the worker to it
    until the edge answered; a roll records the exit its
    change owes into it (:meth:`owe`) only while it is open.
    """

    def __init__(self, enclosing: WriterExitScope | None = None) -> None:
        """Open, holding and owing nothing, inside ``enclosing`` (the scope open where this one opened, if any)."""
        self._enclosing = enclosing
        self._bus: WorkerBus | None = None
        self._owes = False
        self._holds: list[ExitHold] = []
        self._open = True

    @property
    def is_open(self) -> bool:
        """Whether a change can still hold or owe the writer's exit in this scope (it is neither settled nor closed)."""
        return self._open

    @property
    def holds_exit(self) -> bool:
        """Whether a change under this scope holds the worker's exit."""
        return bool(self._holds)

    def hold_exit(self, bus: WorkerBus, change: str) -> None:
        """Hold the worker's exit on ``bus`` for ``change`` until this scope settles or closes.

        The edge that admits the change calls it before the handler runs. One hold serves every
        change under the scope: a later change, or the roll of one, reuses it. A process that does
        not own its exit (a forked job child) holds none. The hold is taken in one step with the
        check that the worker has not decided to leave
        (:meth:`~tai42_skeleton.app.bus.worker_bus.WorkerBus.defer_exit_unless_departing`): a worker that has
        begins no change and raises :class:`WorkerLeavingError`, so the change is refused before it
        validates, persists or broadcasts anything, and the caller retries on a worker that is not
        leaving. Raises ``RuntimeError`` once the scope is closed: the edge already answered, so no
        one would release the hold.
        """
        from tai42_skeleton.app.bus.exit_latch import ExitRefusal

        if not self._open:
            raise RuntimeError(f"writer exit: {change} began after its edge already answered")
        if self._holds or not bus.owns_exit:
            return
        hold = bus.defer_exit_unless_departing(change)
        if isinstance(hold, ExitRefusal):
            raise WorkerLeavingError(hold.reason, change)
        self._holds.append(hold)
        self._bus = bus

    def adopt_hold(self, bus: WorkerBus, hold: ExitHold) -> None:
        """Hold the worker's exit on ``bus`` through ``hold``, taken already, until this scope settles or closes.

        The scope owns ``hold`` from here and releases it on every path. Raises once the scope is
        closed, or when it holds an exit already: one hold serves every change under a scope.
        """
        if not self._open:
            raise RuntimeError(f"writer exit: {hold.reason} handed its hold over after its edge already answered")
        if self._holds:
            raise RuntimeError(f"writer exit: {hold.reason} handed its hold to a scope that holds the exit already")
        self._holds.append(hold)
        self._bus = bus

    def owe(self, bus: WorkerBus) -> None:
        """Record that a change owes the writer's exit on ``bus``, run once this scope settles.

        Raises once the scope is closed: no edge would run the exit any more.
        """
        if not self._open:
            raise RuntimeError("writer exit: a change owes the writer's exit after its edge already answered")
        self._bus = bus
        self._owes = True

    def _take(self) -> tuple[WorkerBus | None, bool, list[ExitHold]]:
        """Close the scope and hand over what it holds and owes: the bus, the debt and the held exits."""
        self._open = False
        taken = self._bus, self._owes, self._holds
        self._bus, self._owes, self._holds = None, False, []
        return taken

    def _holding_enclosing(self) -> WriterExitScope | None:
        """The nearest open enclosing scope that holds or owes the writer's exit, ``None`` when there is none."""
        enclosing = self._enclosing
        while enclosing is not None:
            if enclosing.is_open and (enclosing._owes or enclosing._holds):
                return enclosing
            enclosing = enclosing._enclosing
        return None

    async def settle(self, reason: str = WRITER_EXIT_REASON) -> None:
        """Close the scope: run the writer's exit it owes, for ``reason``, else release the exit it holds.

        The exit owns the held exits from here (:func:`~tai42_skeleton.app.graceful_exit.depart`)
        and releases them on every path; a failed exit raises. A cancel before the worker decided
        to leave is logged at ERROR, since the exit is then not run. A scope that owes nothing releases
        its hold: a recycle op that reached the worker meanwhile leaves it now
        (:meth:`~tai42_skeleton.app.lifecycle.bus_subscription.BusSubscriptionMixin._apply_recycle`).
        """
        bus, owes, holds = self._take()
        if bus is None:
            return
        if not owes:
            for hold in holds:
                bus.release_deferred_exit(hold)
            return
        holder = self._holding_enclosing()
        if holder is not None:
            # An enclosing edge holds the exit until its own answer: this exit waiting on that
            # hold would never end, so the enclosing scope owes it instead and the one exit
            # follows the enclosing answer.
            holder._bus = bus
            holder._owes = True
            holder._holds.extend(holds)
            return
        try:
            await depart(bus, reason, holds)
        except asyncio.CancelledError:
            if bus.departing is None:
                _log_unrun_exit("its edge was cancelled while the exit waited for another change")
            raise

    def abandon(self, why: str) -> None:
        """Close the scope without the exit it owes: release the held exits, ERROR-logging ``why`` when it owed one.

        A no-op when it holds and owes nothing.
        """
        bus, owes, holds = self._take()
        if bus is None:
            return
        for hold in holds:
            bus.release_deferred_exit(hold)
        if owes:
            _log_unrun_exit(why)


_scope: ContextVar[WriterExitScope | None] = ContextVar("tai42_writer_exit_scope", default=None)


@contextmanager
def writer_exit_scope() -> Iterator[WriterExitScope]:
    """Open a writer-exit scope for the edge's work; the changes under it owe the writer's exit into it.

    The edge settles it (:meth:`WriterExitScope.settle`) once it answered; on leaving the block a
    debt left unsettled is abandoned (:meth:`WriterExitScope.abandon`), ERROR-logged and released.
    A scope opened inside another one (a projected tool an HTTP route runs) owns the changes under
    it and settles them itself, unless an open enclosing scope holds or owes the exit when an exit
    is owed here: then the enclosing scope takes it over and the one exit follows the enclosing answer.
    """
    scope = WriterExitScope(_scope.get())
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)
        scope.abandon("its edge closed before the exit ran (the reply was not sent, or the edge failed)")


def open_writer_exit_scope(change: str) -> WriterExitScope:
    """The open writer-exit scope a roll for ``change`` owes the writer's exit into.

    Raises when none is open: the roll is reached from a door no edge settles, so the exit it
    owes would never run.
    """
    scope = _scope.get()
    if scope is None or not scope.is_open:
        raise RuntimeError(
            f"writer exit: {change} rolls the fleet and owes the writer's own restart, but no writer-exit "
            "scope is open — the door it runs on settles no exit"
        )
    return scope


def current_writer_exit_scope(change: str) -> WriterExitScope:
    """The open writer-exit scope the route serving ``change`` holds the worker's exit in.

    Raises when none is open: the route surface holds the exit only under the scope
    :class:`~tai42_skeleton.middleware.writer_exit.WriterExitMiddleware` opens for every request,
    so a held route served outside it is a wiring error.
    """
    scope = _scope.get()
    if scope is None or not scope.is_open:
        raise RuntimeError(
            f"writer exit: {change} is served outside a writer-exit scope — the route surface holds the "
            "exit only under WriterExitMiddleware"
        )
    return scope


def require_writer_exit_held(bus: WorkerBus, change: str) -> None:
    """Raise unless the open writer-exit scope holds the worker's exit for the change that reaches a config door.

    The edge that admitted the change holds the exit before anything of the change runs
    (:meth:`WriterExitScope.hold_exit`, from the operation's or route's ``holds_writer_exit``
    declaration, or the join's own first statement). A door reached under an open scope on a
    worker that owns its exit with no hold is an undeclared change: raised, never held late, since
    a hold taken here would refuse the change after its work began. With no scope open (a
    host-side process, the boot converge) nothing is required: that door settles no exit.
    """
    scope = _scope.get()
    if scope is None or not scope.is_open or not bus.owns_exit or scope.holds_exit:
        return
    raise RuntimeError(
        f"writer exit: {change} reached a config door with no hold on the writer's exit — "
        "its operation or route declares holds_writer_exit"
    )
