"""The process's live serving generation: the current epoch, its in-flight accounting and the dispatch slot.

An **epoch** is the process's live serving generation. A reload builds the next one off to the side
and swaps it in whole (:mod:`~tai42_skeleton.app.epoch_build`), so every read here answers one
generation.

The process spine stays process-lifetime and is deliberately NOT rebuilt per epoch:
the ``TaiMCP`` identity, the worker bus + subscription, ``reload_gate``, the boot
sentinel, the prometheus objects, and the route registry (a dedup-once metadata map).
These are the intentional exemptions — process-global by design, not cleanup targets.
What an epoch owns is the serving handle the dispatch slot points at, its fresh
FastMCP + feature collaborators (the ``ServingCore``), the per-epoch in-flight
accounting, and the periodic loops that must retire with it.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tai42_kit.client_epoch import current_client_epoch
from tai42_kit.settings import unbind_respawn_class_env

from tai42_skeleton.app.applied_env import clear_applied_env
from tai42_skeleton.app.retired_generations import detach_retired_generations
from tai42_skeleton.utils.tasks import cancel_and_wait

if TYPE_CHECKING:
    from starlette.types import ASGIApp

    from tai42_skeleton.app.admission import Admission
    from tai42_skeleton.app.server import ServingCore
    from tai42_skeleton.app.sub_mcp_lifespan import SubAppLifespan

logger = logging.getLogger(__name__)


@dataclass
class Epoch:
    """One serving generation.

    ``number`` is the client epoch the generation was born under
    (``current_client_epoch``), so its retired pools and its stale-settings sweep key
    on it. ``serving_app`` is the ASGI handle the dispatch slot serves for this
    generation; its serving surface (:meth:`record_serving_surface`) is the object every
    request it serves points at. In-flight work (served requests, session calls and backend
    jobs on the serving loop) is counted against the epoch that admitted it, so a retire
    drains exactly this generation's live work.
    """

    number: int
    serving_app: ASGIApp | None = None
    # This generation's serving surface: the fresh FastMCP + its feature
    # collaborators. Owned here so a retire drops exactly this generation's core and
    # the process-spine app resolves the live generation's collaborators through it.
    core: ServingCore | None = None
    # The dedicated task holding this generation's FastMCP lifespan (its
    # streamable-http session-manager task group) open. Retiring the generation
    # ``aclose()``s it, terminating this generation's transports.
    supervisor: SubAppLifespan | None = None
    # The work engaged with the reload gate on behalf of this generation (see
    # :func:`gate_party`): the admitted work and tool-run supervisors that drive a gated body
    # (until they finish) and those waiting to acquire the gate or another lock whose holder
    # may drive this generation's retire (:func:`hold_recorded`). A retire never counts them
    # against the drain budget and never closes this generation's transports under them.
    # Admitted work or a task can wait more than once at a time (two calls of one SSE session
    # share the session stream's record; two child tasks of one supervised run share the run),
    # so ``waiting_tasks`` counts each task's concurrent waits and an admission record its own.
    driving: set[Admission] = field(default_factory=set)
    waiting: set[Admission] = field(default_factory=set)
    driving_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    waiting_tasks: Counter[asyncio.Task[Any]] = field(default_factory=Counter)
    _surface: weakref.ref[object] | None = None
    _in_flight: int = 0
    _idle: asyncio.Event = field(default_factory=asyncio.Event)
    # Set whenever work of this generation starts waiting on a recorded lock, so a
    # synchronous drain stops waiting and the retire defers instead.
    _engagement: asyncio.Event = field(default_factory=asyncio.Event)
    # Set whenever a wait of work of this generation on a recorded lock ends, so the deferred
    # retire tail waits for the generation's waiters without holding the loop.
    _wait_ended: asyncio.Event = field(default_factory=asyncio.Event)
    _periodic_cancels: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Start the generation idle, before any work has entered it."""
        # Born idle: no work has been admitted on this generation yet.
        self._idle.set()

    # -- per-epoch in-flight accounting ----------------------------------------

    def admit(self) -> None:
        """Count one unit of admitted work against this generation."""
        self._in_flight += 1
        self._idle.clear()

    def release(self) -> None:
        """Release one unit of admitted work, marking the generation idle when none remain."""
        # Never drops below zero: a double release would falsely mark the epoch idle
        # while work is still in flight and let the retire force-close under it.
        self._in_flight = max(0, self._in_flight - 1)
        if self._in_flight == 0:
            self._idle.set()

    @property
    def in_flight(self) -> int:
        """The count of units of work (requests, session calls, backend jobs) currently admitted on this generation."""
        return self._in_flight

    def record_serving_surface(self, surface: object) -> None:
        """Record the object every request this generation serves points at (its ``scope["app"]``).

        Held weakly: what a served request leaves behind (a context a runtime timer or task
        keeps, an open stream) reaches the generation through this object, so once it is
        collected nothing a request left behind reaches the generation any more.
        """
        self._surface = weakref.ref(surface)

    def serving_surface(self) -> object | None:
        """This generation's recorded serving surface, or ``None`` when none was recorded or it was collected."""
        return None if self._surface is None else self._surface()

    def drop_serving_surface(self) -> None:
        """Drop this generation's serving handle, core and lifespan supervisor.

        The retire calls it once the generation is drained and closed, so the epoch object
        the retire itself keeps no longer reaches the generation's collaborators (and the
        settings they read) when the retired generation is certified.
        """
        self.serving_app = None
        self.core = None
        self.supervisor = None

    async def close_transports(self) -> None:
        """Close this generation's FastMCP lifespan, and with it the sub-MCP apps opened for this generation.

        The lifespan's close first ends the sessions its transport keeps outside the lifespan
        (an SSE app's, see :meth:`~tai42_skeleton.app.sub_mcp_lifespan.SubAppLifespan.aclose`);
        the streamable-HTTP session manager terminates its own on the lifespan's exit.
        """
        if self.supervisor is not None:
            await self.supervisor.aclose()

    @property
    def engaged(self) -> bool:
        """Whether any work of this generation drives the reload gate or waits on a recorded lock."""
        return bool(self.driving or self.waiting or self.driving_tasks or self.waiting_tasks)

    @property
    def gate_waiters(self) -> bool:
        """Whether admitted work or a tool-run supervisor of this generation is waiting to acquire a recorded lock."""
        return bool(self.waiting or self.waiting_tasks)

    def note_gate_wait(self) -> None:
        """Signal that work of this generation started waiting on a recorded lock (see :meth:`_drain_in_flight`)."""
        self._engagement.set()

    def begin_task_wait(self, task: asyncio.Task[Any]) -> None:
        """Record one wait of the tool-run supervisor ``task`` on a recorded lock."""
        self.waiting_tasks[task] += 1
        self.note_gate_wait()

    def end_task_wait(self, task: asyncio.Task[Any]) -> None:
        """Record that one wait of ``task`` on a recorded lock ended."""
        self.waiting_tasks[task] -= 1
        if self.waiting_tasks[task] <= 0:
            del self.waiting_tasks[task]
            self.note_wait_ended()

    def note_wait_ended(self) -> None:
        """Signal that a wait of work of this generation on a recorded lock ended (see :meth:`_wait_gate_waiters`)."""
        self._wait_ended.set()

    async def _wait_gate_waiters(self) -> None:
        """Wait until no admitted work or tool-run supervisor of this generation waits on a recorded lock.

        Unbounded here by design, as :meth:`_wait_driving` is: a waiter moves once the lock's
        holder releases it, and the holder's own bounds bound that. Suspends on each wait's
        end, so the loop keeps running the holder meanwhile.
        """
        while self.gate_waiters:
            self._wait_ended.clear()
            await self._wait_ended.wait()

    async def _wait_driving(self) -> None:
        """Wait for all admitted work and every tool-run supervisor driving a gated body of this generation to finish.

        The wait has no bound of its own. A driver's remaining work is the reload's own tail,
        which the gated body's own bounds bound (the rebuild, the fleet apply timeout, a
        recycle step), and then the writing of its reply. A call of an SSE session is
        admitted work of its own here, and its record finishes only once its session stream's
        ASGI ``send`` of the reply has returned; that send waits on the client's reads, so a
        connected SSE client that stops reading holds this wait (and the deferred retire tail
        behind it) until it reads again or its connection drops. On a serve worker's stop,
        uvicorn's ``timeout_graceful_shutdown`` still caps it. The close that ends the session
        therefore comes after the driver's answer is written. The sets are live, so a driver
        that engages during the wait is seen.
        """
        while True:
            admitted = list(self.driving)
            tasks = list(self.driving_tasks)
            if not admitted and not tasks:
                return
            for state in admitted:
                await state.finished.wait()
                self.driving.discard(state)
            for task in tasks:
                await asyncio.wait([task])
                self.driving_tasks.discard(task)

    @property
    def answered(self) -> bool:
        """Whether no admitted work of this generation is in flight and none of its work drives or waits on a lock."""
        return self._idle.is_set() and not self.engaged

    async def wait_answered(self) -> None:
        """Wait until this generation is :attr:`answered`.

        Covers the counted admitted work, the work driving a gated body and the work waiting on a
        recorded lock (uncounted while it waits, counted again once it moves); a drain-exempt
        stream is not counted, so it never holds the wait. Unbounded here, as
        :meth:`_wait_driving` is: the work's own bounds bound it.
        """
        while not self.answered:
            await self._idle.wait()
            await self._wait_driving()
            await self._wait_gate_waiters()

    def register_periodic_loop(self, cancel: Callable[[], Awaitable[None]]) -> None:
        """Register a cancel-and-await callback for a periodic loop this generation owns.

        Covers the marketplace advisories poll, the conversations delivery sweep, the hook-runs
        sweep, the states outbox sweep and the sandbox reap loop. Every registered loop is cancelled when the
        epoch retires, so a retired generation leaves no timer running against the
        fresh one.
        """
        self._periodic_cancels.append(cancel)

    async def _drain_in_flight(self, deadline: float, *, until_gate_wait: bool = False) -> bool:
        """Wait, bounded by ``deadline``, for this generation's admitted work to finish.

        Counts only the work that can finish on its own: work driving a gated body has
        released its slot (:func:`gate_party`), as has a drain-exempt stream, and work
        waiting on a recorded lock is not counted while it waits. Work still in flight past
        the budget is logged loudly and the retire proceeds (the fresh epoch already serves new
        traffic). With ``until_gate_wait`` the wait also ends, unreported, as soon as work of
        this generation starts waiting on a recorded lock, and the call returns ``True``: the drain
        is not finished, and its caller either hands it to the deferred tail or resumes it.
        Returns ``False`` once the generation is idle or the budget is spent.
        """
        if self._idle.is_set():
            return False
        idle = asyncio.ensure_future(self._idle.wait())
        waits = [idle]
        if until_gate_wait:
            self._engagement.clear()
            waits.append(asyncio.ensure_future(self._engagement.wait()))
        try:
            done, _pending = await asyncio.wait(waits, timeout=deadline, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        if not done:
            logger.error(
                "epoch %d retire: %d unit(s) of work still in flight after the drain budget",
                self.number,
                self._in_flight,
            )
            return False
        return idle not in done and not self._idle.is_set()

    async def _cancel_periodic_loops(self, deadline: float) -> None:
        """Cancel every periodic loop this generation owns, each BOUNDED by ``deadline``.

        A loop's cancel awaits the loop task's cancellation unwind; if that unwind blocks
        — e.g. an outbound-HTTP poll (the marketplace advisories poll) closing its client
        mid-flight — an unbounded await would wedge this synchronous retire, and with it a
        door-driven reload's own request (an install/apply POST hanging to the client
        timeout). Bound each cancel: a loop that overruns is logged and abandoned (its task
        was already ``.cancel()``ed and dies in the background), so the retire always makes
        progress.
        """
        for cancel in self._periodic_cancels:
            # The cancel runs as its own task, so the bound holds even for a cancel that
            # suppresses ``CancelledError`` around its await of the loop task (it would
            # otherwise swallow the timeout's own cancellation and return as if done).
            unwind = asyncio.ensure_future(cancel())
            try:
                done, _pending = await asyncio.wait([unwind], timeout=deadline)
            except asyncio.CancelledError:
                unwind.cancel()
                raise
            if not done:
                unwind.cancel()
                logger.error(
                    "epoch %d retire: a periodic-loop cancel exceeded the %.1fs budget; abandoning it",
                    self.number,
                    deadline,
                )
                continue
            failure = unwind.exception()
            if failure is not None:
                logger.error("epoch %d retire: a periodic-loop cancel failed", self.number, exc_info=failure)


# -- process serving generation ------------------------------------------------

# The live serving generation and the ASGI dispatch's swap slot the build re-points.
# Established once (the epoch core by ``app_context``, the dispatch slot by the worker
# lifespan) and dropped at worker-lifespan exit.
_current: Epoch | None = None
_serving_slot: dict[str, Any] | None = None


# Builds the serving app on the transport the process serves (recorded by the worker
# lifespan with the boot serving app), so every rebuilt generation serves the transport
# the boot one does; ``None`` while no boot serving app is attached.
_serving_app_builder: Callable[[], ASGIApp] | None = None

# Whether the worker booted its streamable-HTTP transport stateless, recorded with the
# dispatch slot (``None`` while no boot serving app is attached). A streamable-HTTP sub-MCP
# app is built in the same mode, so a multi-worker deployment's sub-MCP sessions are never
# pinned to one worker.
_boot_stateless_http: bool | None = None

# The epoch a build's work in this context belongs to; ``None`` for work no build started.
# Set by :func:`building` in the build's own steps; a task those steps start keeps it after the
# epoch is swapped in, when it serves that same generation live (a sub-app's lifespan
# supervisor, :mod:`~tai42_skeleton.app.sub_mcp_lifespan`). Work sees it when it runs in a
# context that carries it: an asyncio task or an ``asyncio.to_thread`` call those steps start
# copies the current context and sees it; one run in a context built without it (passed as
# ``context=`` or entered with ``Context.run``, as ``fork_gate.rebuild_context()`` is), a
# ``threading.Thread`` and a ``loop.run_in_executor`` call do not, nor does a request, a worker
# or a loop started anywhere else. The serving-core accessor resolves the core of this epoch,
# which is not yet the live ``_current`` while it is built.
_building_epoch: ContextVar[Epoch | None] = ContextVar("tai42_building_epoch", default=None)


def current_epoch() -> Epoch:
    """The live serving generation, or a loud error before the worker lifespan installs the boot epoch.

    Epoch-scoped caches key on ``current_epoch().number``.
    """
    if _current is None:
        raise RuntimeError("no serving epoch is installed — enter the worker lifespan first")
    return _current


def current_epoch_or_none() -> Epoch | None:
    """The live serving generation, or ``None`` — the non-raising accessor.

    For a caller that runs outside a worker lifespan (an embedded read, a probe).
    """
    return _current


def retire_with_current_epoch(task: asyncio.Task[None]) -> None:
    """Register the periodic loop ``task`` with the live epoch, whose retire cancels it and awaits its end.

    A no-op when no epoch is installed. ``task`` runs on the serving loop, the loop the retire runs on.
    """
    epoch = current_epoch_or_none()
    if epoch is None:
        return

    async def _cancel() -> None:
        if not task.done():
            await cancel_and_wait(task)

    epoch.register_periodic_loop(_cancel)


def start_periodic_loop(
    loop: Coroutine[Any, Any, None],
    *,
    name: str,
    on_done: Callable[[asyncio.Task[None]], None],
    replacing: asyncio.Task[None] | None = None,
) -> asyncio.Task[None]:
    """Start the periodic ``loop`` on the running loop, in place of ``replacing``, and retire it with the live epoch.

    ``replacing`` is cancelled where it still runs, and not waited on. ``on_done`` is called with the
    task at its end, a cancelled one's too.
    """
    if replacing is not None and not replacing.done():
        replacing.cancel()
    task = asyncio.create_task(loop, name=name)
    task.add_done_callback(on_done)
    retire_with_current_epoch(task)
    return task


def epoch_being_built() -> Epoch | None:
    """The epoch the work in this context is building, or ``None`` for work that serves the live generation."""
    return _building_epoch.get()


@contextmanager
def building(epoch: Epoch) -> Iterator[None]:
    """Mark the enclosed work as the build of ``epoch``: its serving-core reads resolve ``epoch.core``."""
    token = _building_epoch.set(epoch)
    try:
        yield
    finally:
        _building_epoch.reset(token)


def is_epoch_rebuild_in_progress() -> bool:
    """True in the work of a build populating a new generation, and in the tasks it starts in its own context.

    True in a RELOAD's build steps and in a task they start in their own context, which keeps
    the mark after the swap; never in work no build started: cold boot (it installs its core
    through ``install_boot_core`` without the mark), requests and workers. Lets a build-time
    step (the MCP viability probe) wait the short reload wait instead of the whole start
    budget, so an unreachable server can't stall a live reload.
    """
    return _building_epoch.get() is not None


def install_boot_core(core: ServingCore) -> Epoch:
    """Establish the boot serving generation's core, called once by ``app_context`` before ``start()`` runs.

    So ``start()`` and the epoch handlers register into this generation's
    FastMCP, and every process-spine read resolves to it. The dispatch slot +
    serving app are attached later by the worker lifespan
    (:func:`attach_boot_serving_app`); an embedded / pure-``app_context`` caller
    needs no serving app. The boot epoch's number is the current client epoch.
    """
    # The applied stored-env set (``applied_env.applied_env_keys``) is owned by the cold-boot
    # env bridge, which ran BEFORE this and populated it with the stored-env keys it applied;
    # a later reload's removed-key reconciliation depends on those keys, so this must NOT
    # reset it. Between contexts in one process ``clear_epoch`` clears it at teardown.
    global _current
    _current = Epoch(number=current_client_epoch(), core=core)
    return _current


def attach_boot_serving_app(
    serving_app: ASGIApp,
    app_state: dict[str, Any],
    build_serving_app: Callable[[], ASGIApp],
    *,
    stateless_http: bool,
) -> None:
    """Point the ASGI dispatch slot at the boot serving app.

    Called by the worker lifespan after it builds the serving app and enters its FastMCP
    lifespan. Records the slot the build+swap primitive re-points,
    ``build_serving_app``, which builds a serving app on the same transport (SSE, or
    stateful or stateless streamable HTTP) for every rebuilt generation, and whether that
    transport is stateless (:func:`boot_stateless_http`).
    """
    global _serving_slot, _serving_app_builder, _boot_stateless_http
    _serving_slot = app_state
    _serving_app_builder = build_serving_app
    _boot_stateless_http = stateless_http
    current_epoch().serving_app = serving_app
    app_state["app"] = serving_app


def boot_stateless_http() -> bool | None:
    """Whether the worker booted its streamable-HTTP transport stateless.

    ``None`` while no boot serving app is attached (an embedded ``app_context`` caller
    serves no transport), which leaves a streamable-HTTP build to fastmcp's own
    ``stateless_http`` setting.
    """
    return _boot_stateless_http


def serving_app_builder() -> Callable[[], ASGIApp] | None:
    """The builder every rebuilt generation builds its serving app with: the boot one's transport.

    ``None`` while no boot serving app is attached.
    """
    return _serving_app_builder


async def clear_epoch() -> None:
    """Drop the process serving generation, closing its FastMCP lifespan.

    Terminating its transports so a later lifespan in the same process starts
    from a clean slate.
    """
    global _current, _serving_slot, _serving_app_builder, _boot_stateless_http
    current = _current
    if current is not None:
        await current.close_transports()
    _current = None
    _serving_slot = None
    _serving_app_builder = None
    _boot_stateless_http = None
    clear_applied_env()
    unbind_respawn_class_env()
    detach_retired_generations()


def _swap(new_epoch: Epoch) -> Epoch:
    """Publish the new generation atomically.

    The current-epoch pointer and the ASGI dispatch slot flip together, so no
    request ever sees a half-swapped surface.
    """
    global _current
    old = _current
    if old is None:
        raise RuntimeError("cannot swap epochs before the boot epoch is installed")
    _current = new_epoch
    if _serving_slot is not None:
        _serving_slot["app"] = new_epoch.serving_app
    return old
