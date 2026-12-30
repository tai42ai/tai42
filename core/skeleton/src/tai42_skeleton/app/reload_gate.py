"""The process-wide reload gate — the mutual-exclusion seam between an admin config reload and the live serving surface.

A reload (`admin.reload_config` / `admin.reload_mcp` / the failed-MCP re-probe's apply of
the servers it recovered) re-reads env, resets settings caches, re-imports the manifest modules and re-probes
every MCP server. Its body is a coroutine awaited on the loop the process serves from,
whatever loop its door is driven from (an in-process backend job's own loop included): the
generation it builds, its FastMCP lifespan and background loops, the ``PresetManager``'s
``asyncio.Lock``s, the per-loop MCP client pools and the MCP server starts all belong to
that one loop, so every step of the body runs there:

* :meth:`ReloadGate.run` holds the gate's process lock and awaits the body on the serving
  loop. An MCP re-probe body awaits its probes, so the loop keeps serving between its
  steps. A config reload rebuilds the generation on the serving loop: the
  proposed env and the cleared settings caches are process-wide, so the swap is atomic
  for live requests only while nothing is served, and health/readiness probes, MCP
  keepalives, in-flight streams and the generation's timers pause while a synchronous
  step of the rebuild (a module import) holds the loop. The worker-bus heartbeat runs on
  its own thread and does not pause, except in a process run under a process prelude,
  where it is a task of the loop (:mod:`tai42_skeleton.app.bus.life`);
* while a reload body holds the gate (:meth:`ReloadGate.run`, read as
  :attr:`ReloadGate.reloading`), routes that dispatch a run or mutate the live
  tool/agent registries answer :meth:`reject_response` (HTTP 503, retriable), and
  the FastMCP session surface rejects tool calls the same way. Health, liveness
  and read-only GETs keep answering. A holder that only waits a reload out or reads
  under the lock (:meth:`ReloadGate.synchronized`) closes no door;
* a body declared ``reimports=True`` ALSO holds ``fork_gate.exclusive_async`` around the
  body, which excludes the OTHER live consumers of this process's modules:
  a backend work loop that forks a job child, and a backend job that runs in this
  process. A re-importing body pops the manifest modules out of ``sys.modules`` and
  re-imports them (``tai42_skeleton.app.importer``); a child forked during that window
  inherits a held ``importlib`` per-module lock whose owner thread does not exist
  post-fork — it blocks forever on that import and wedges the work loop monitoring it —
  and an in-process job imports against the module table the re-import is tearing
  down. The reload lock cannot cover this: a job neither takes it nor waits on it,
  whether it runs on a worker thread, on a green thread, or as a coroutine on the
  serving loop itself (arq). ``reimports`` is REQUIRED and explicit at every call site
  rather than defaulted, so adding a door is a decision about the fork gate, not an
  omission. A job that starts a re-importing reload itself is never waited for by its
  own reload. A job queued on the lock behind another reload is not waited for either:
  its fork-gate job span is parked while it waits (``ForkGate.parked_span``), so it can
  neither import nor fork, and it counts again before the job runs on.

Only ``reload_config`` re-imports. ``reload_mcp`` / ``deregister_mcp`` /
``reload_failed_mcps`` and the failed-MCP re-probe's apply of its outcomes (a background
pass's recoveries, a late start outcome) re-probe MCP servers or rebind tools against
modules already in ``sys.modules``; they declare ``reimports=False`` and do NOT stall a forking
backend's jobs, which matters because an MCP re-probe can take a while and job
throughput should not pay for it.

The lock is one per process, not one per event loop
(:class:`~tai42_kit.process_lock.ProcessLock`): a holder on any loop and any thread
excludes every other, the serving loop's and a backend job's private loop's alike.
Each waiter waits on a dedicated thread of its own, so the loop it runs on keeps
running, and waiters take the lock in arrival order.

A forked child starts with the gate free. A backend pool forks its job children at
any moment, including while the parent holds the gate; the child inherits that held
lock, whose holder thread is the parent's and does not exist in the child, so the
child would answer ``reloading`` to every gated call for its whole life. The child
runs no reload of its own (a reload in the parent reaches its children by re-forking
them), so nothing in it is ever reloading.

The lock is never taken bare. Every holder enters through one of two context managers,
which record on the serving generation the work engaged with the gate
(:class:`GateParty`), so a retire of that generation never severs it. Admitted work waiting
for the lock cannot move, so it leaves the in-flight count while it waits:

* :meth:`ReloadGate.driving` — the holder runs a gated body (:meth:`ReloadGate.run`).
  While it waits for the lock its admitted work or tool-run supervisor is recorded as
  waiting; once it holds the lock it is recorded as driving until it finishes, and its
  admitted work leaves the in-flight count: it cannot finish before the gate is released,
  which happens only after the retire it drives has returned.
* :meth:`ReloadGate.synchronized` — the holder only waits a reload out or reads under
  the lock (a tool lookup that missed mid-rebuild, a re-probe pass's snapshot, a retire or
  exit waiting a reload out). It is recorded as waiting while it waits and is ordinary
  in-flight work again once it holds the lock. Work the running reload body may itself be
  awaiting waits through :meth:`ReloadGate.wait_out`, which never waits for that body.

Both acquire through :func:`hold_recorded`, as does any other lock whose holder may drive a
retire (the config-write lock a settings-profile apply holds across its build, and the stored
files' records lock its configuration hold keeps across the same build), so every such waiter is
recorded the same way. A blocking span taken off the loop (the config store's
exclusive write span) is entered through :func:`hold_recorded_blocking`, which records its
waiter the same way. Both record through :func:`recorded_wait`, which also records a wait with
no lock: admitted work waiting on work outside this process that may drive its reload (a queued
job's result, through ``app.lifecycle.waiting_on_fleet_work``). Both helpers park the caller's
fork-gate job span while they wait (``ForkGate.parked_span``), so a job queued behind a
reload's holder never holds that reload up, and counts again before it runs.

A call of an SSE session acts for its own admission record, not the session stream's
(:func:`~tai42_skeleton.app.admission.admit_session_call`), so it is recorded exactly as a
request is and its record finishes once its session stream has written its reply. A backend
job running on the serving loop acts for its own admission record too
(:func:`~tai42_skeleton.app.admission.admitted_job`).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
)
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from starlette.responses import JSONResponse
from tai42_kit.fork_gate import JOB_SPAN_WAIT_SECONDS, fork_gate
from tai42_kit.process_lock import ProcessLock

if TYPE_CHECKING:
    from tai42_skeleton.app.admission import Admission
    from tai42_skeleton.app.epoch import Epoch

T = TypeVar("T")

# The reload body the running work belongs to; a mark of a body that has ended names none.
_body_mark: contextvars.ContextVar[object | None] = contextvars.ContextVar("reload_gate_body", default=None)

logger = logging.getLogger(__name__)

# The single retriable-rejection message, shared by the HTTP 503 body and the
# FastMCP session-tool rejection so a client sees one consistent surface.
REJECT_MESSAGE = "reloading — the server is applying a config reload; retry shortly"

# How long a re-importing rebuild waits for the open job spans (a fork instant, or a
# whole in-process job) to close before it starts — the one budget for every door
# (:meth:`ReloadGate.run`, with ``reimports=True``).
#
# This is a DELIBERATE bound against the fleet apply deadline, not a wait sized to the
# work. How long a job span actually lasts depends on the pool:
#
# * PREFORK (the default): a span is ~the ``os.fork()`` instant — the child inherits a
#   snapshot of the import locks and is immune thereafter — so a reload's wait here is
#   normally milliseconds, however long the job itself runs.
# * IN-PROCESS pools (solo, threads, gevent, eventlet, and arq, whose jobs are
#   coroutines on the serving loop): the job runs IN the worker process, so its span
#   lasts the whole job. The dispatch job timeout (300 s by
#   default) is the NOMINAL bound, ten times this budget, but on these pools it is not
#   reliably enforceable: a job wedged in a C-blocked call runs past it. The degraded
#   proceed below is what actually bounds this side.
#
# A reload therefore proceeds UNGUARDED in these cases of this gate's own, logging the fork
# gate's ERROR in the first three, where its wait overruns: an in-process job that has already been running
# longer than 30s; an in-process job whose own ``threading`` thread (one that does not carry the
# job's context) forks or enters a span while the reload is pending, so that thread waits
# behind the reload and the job's span stays open until the budget runs out; a fork
# instant that happens to collide with the tail of an exhausted quiesce. Two run with no log
# line: an in-process job whose own sibling task (one that shares the job's context) imports
# while the job's wait on a recorded lock is parked; and an in-process job that starts a
# re-importing reload itself, whose sibling task imports or forks while that reload re-imports —
# the reload never waits for the span of the job that started it, so the sibling runs beside the
# re-import. The fork gate and the fork guard keep residual cases of their own (a span whose
# wait outlasts its bound, a fork on an event loop's thread or from the rebuild's own body while
# a rebuild holds the gate), listed in :mod:`tai42_kit.fork_gate` and :mod:`tai42_kit.fork_guard`.
# In each, the job or the child is exposed to the re-import race the gate otherwise
# closes. That is the accepted tradeoff: the alternative is a reload that misses the apply
# deadline (and, on a sibling, blocks fleet convergence) behind a long-running job, or a job's
# own reload that spends its whole budget waiting on the job that is waiting on it.
FORK_QUIESCE_SECONDS = 30.0


@dataclass(eq=False)
class GateParty:
    """Admitted work or a background run that is about to wait, recorded on its generation while it waits.

    It waits on something that may itself drive the generation's retire: the holder of a lock,
    or work outside the process. The generation records the parties of the reload gate and those
    of every :func:`recorded_wait`. ``admission`` is the admission record of the request, session
    call or job it acts for (``None`` off admitted work); ``task`` is the tool-run supervisor whose run it belongs to
    (its own task, or a child task of it such as an agent's tool call) and ``task_epoch`` the
    generation that admitted that run (both ``None`` outside a run of the live generation). A party with
    neither records nothing (the bus subscription, a periodic loop, the retire's own tail).
    """

    admission: Admission | None
    task: asyncio.Task[Any] | None
    task_epoch: Epoch | None

    def wait(self) -> None:
        """Record the party as waiting on the lock; its admitted work leaves the in-flight count while it waits."""
        if self.admission is not None:
            self.admission.begin_wait()
        if self.task is not None and self.task_epoch is not None:
            self.task_epoch.begin_task_wait(self.task)

    def stop_waiting(self) -> None:
        """Record that the party no longer waits (it acquired the lock, or gave up)."""
        if self.admission is not None:
            self.admission.end_wait()
        if self.task is not None and self.task_epoch is not None:
            self.task_epoch.end_task_wait(self.task)

    def drive(self) -> None:
        """Record the party as driving a gated body until its admitted work or supervisor finishes.

        Driving admitted work leaves the in-flight count (its slot is released once): it cannot
        finish before the gate is released, which happens only after a retire it drives has
        returned, so the retire waits for it apart from the drain budget.
        """
        if self.admission is not None:
            self.admission.epoch.driving.add(self.admission)
            self.admission.release_slot()
        if self.task is not None and self.task_epoch is not None and not self.task.done():
            epoch = self.task_epoch
            epoch.driving_tasks.add(self.task)
            self.task.add_done_callback(epoch.driving_tasks.discard)


def gate_party() -> GateParty:
    """The current admitted work and tool-run supervisor, for a recorded lock wait to record on their generation."""
    from tai42_skeleton.app.admission import current_admission
    from tai42_skeleton.app.epoch import current_epoch_or_none
    from tai42_skeleton.operations.tool_runs.supervisor import running_supervisor

    supervisor = running_supervisor()
    task: asyncio.Task[Any] | None = None
    task_epoch: Epoch | None = None
    if supervisor is not None:
        live = current_epoch_or_none()
        if live is not None and live.number == supervisor[1]:
            task, task_epoch = supervisor[0], live
    return GateParty(admission=current_admission(), task=task, task_epoch=task_epoch)


@asynccontextmanager
async def recorded_wait(party: GateParty | None = None) -> AsyncIterator[GateParty]:
    """Record ``party`` (the current one by default) as waiting for the span; yields the party.

    For a wait on work that may drive a retire of the waiter's generation (a lock's holder, work
    outside this process whose change reloads it): the waiter cannot move before that work ends,
    so the retire never counts it against the drain budget and never severs it. Once the span
    ends the party is ordinary work again, drained like any other.
    """
    party = gate_party() if party is None else party
    party.wait()
    try:
        yield party
    finally:
        party.stop_waiting()


@asynccontextmanager
async def hold_recorded[Held](
    acquisition: AbstractAsyncContextManager[Held], party: GateParty | None = None
) -> AsyncIterator[tuple[GateParty, Held]]:
    """Enter the lock hold ``acquisition`` with ``party`` (the current one by default) in a :func:`recorded_wait`.

    For a lock whose holder may drive a retire of the waiter's generation. Its fork-gate job span
    is parked while it waits (:meth:`~tai42_kit.fork_gate.ForkGate.parked_span`), as the holder
    may be starting a re-import, and counts again before it holds the lock. A waiter stopped
    (cancelled, timed out) while its span counts again, or whose wait's end raises, does not keep
    the lock. Yields the party and what the acquisition entered, the hold exited on exit.
    """
    async with AsyncExitStack() as holding:
        async with recorded_wait(party) as party, fork_gate.parked_span(timeout=JOB_SPAN_WAIT_SECONDS):
            entered = await holding.enter_async_context(acquisition)
        yield party, entered


class _ThreadEntry:
    """A blocking sync span entered on a worker thread, closed by the thread itself once abandoned.

    The awaiting task can be cancelled while the thread still blocks on entry. The thread then
    finishes entering with no one left to exit the span, so :meth:`enter` exits it at once when
    :meth:`abandon` came first; when the entry finished first, :meth:`abandon` reports it and the
    caller exits. An entry that fails after :meth:`abandon` is logged, as no awaiter is left to
    receive it; one that fails first is kept in :attr:`error` for the caller, whose cancellation
    may have cancelled the future that carried it.
    """

    def __init__(self, span: AbstractContextManager[None]) -> None:
        self._span = span
        self.stack = ExitStack()
        self._guard = threading.Lock()
        self._entered = False
        self._abandoned = False
        self.error: BaseException | None = None

    def enter(self) -> None:
        try:
            self.stack.enter_context(self._span)
        except BaseException as error:
            with self._guard:
                abandoned = self._abandoned
                if not abandoned:
                    self.error = error
            if abandoned:
                # The awaiting task is gone, so nothing can receive this error but the log.
                logger.exception("entering a blocking span failed after its waiter was cancelled")
            raise
        with self._guard:
            if not self._abandoned:
                self._entered = True
                return
        try:
            self.stack.close()
        except BaseException:
            # The awaiting task is gone, so nothing can receive this error but the log.
            logger.exception("exiting a blocking span entered after its waiter was cancelled failed")
            raise

    def abandon(self) -> bool:
        """Mark the entry abandoned; return whether the span was already entered (the caller exits it).

        From here on :attr:`error` no longer changes: it holds the entry's error if the entry
        failed first, else ``None``.
        """
        with self._guard:
            self._abandoned = True
            return self._entered


async def _exit_on_thread(entry: _ThreadEntry) -> None:
    """Exit the entered span on a worker thread, returning only once the exit has completed.

    A cancellation that lands meanwhile is held until the exit is done and then re-raised; an
    error from the exit propagates instead, with the held cancellation as its ``__context__``.
    """
    # A plain executor future rather than a task: a loop teardown cancels every task, which would
    # leave the exit running unawaited and lose its error.
    exiting = asyncio.get_running_loop().run_in_executor(None, contextvars.copy_context().run, entry.stack.close)
    cancelled: asyncio.CancelledError | None = None
    while not exiting.done():
        try:
            # ``wait`` neither cancels the exit nor raises its error: it only returns once it is done.
            await asyncio.wait((exiting,))
        except asyncio.CancelledError as exc:
            if cancelled is None:
                cancelled = exc
    try:
        exiting.result()
    except BaseException as error:
        if cancelled is not None:
            error.__context__ = cancelled
        raise
    if cancelled is not None:
        raise cancelled


@asynccontextmanager
async def hold_recorded_blocking(span: AbstractContextManager[None], party: GateParty) -> AsyncIterator[None]:
    """Hold the blocking sync ``span`` on a worker thread, with ``party`` recorded as waiting while it blocks.

    The off-loop counterpart of :func:`hold_recorded`, for a span whose entry blocks the thread
    until another holder, possibly in another process, leaves it. The serving loop keeps running
    while it blocks, in a :func:`recorded_wait` of the party. A waiter abandoned before its entry
    completed returns at once and leaves the entry to its thread, which exits the span as soon as
    entry completes; a waiter whose cancellation lands as its entry completes exits the span
    itself before it returns. The caller's fork-gate job span is parked while the entry blocks,
    as :func:`hold_recorded` parks it, and counts again before the holder runs on. The span must therefore
    exclude on its own and tolerate being entered and exited on different threads. The exit always
    completes before the holder returns: a cancellation during it is re-raised afterwards, and an
    error entering or exiting the span propagates; an entry that fails after its waiter returned
    is logged, as no one is left to receive it.
    """
    entry = _ThreadEntry(span)
    async with recorded_wait(party):
        try:
            async with fork_gate.parked_span(timeout=JOB_SPAN_WAIT_SECONDS):
                await asyncio.to_thread(entry.enter)
        except BaseException as stopped:
            if entry.abandon():
                await _exit_on_thread(entry)
            elif entry.error is not None and entry.error is not stopped:
                # The entry failed, but the cancellation reached the waiter instead of the error.
                raise entry.error from stopped
            raise
    try:
        yield
    finally:
        await _exit_on_thread(entry)


class ReloadGate:
    """Process-wide reload lock plus its retriable-rejection response.

    Instantiated once per process (the module-level :data:`reload_gate`
    singleton). The lock is the process's, held from any event loop and thread.
    """

    def __init__(self) -> None:
        """Create the gate with its lock free and no reload body holding it."""
        self._lock = ProcessLock()
        self._reloading = False
        self._running_body: object | None = None

    @asynccontextmanager
    async def driving(self) -> AsyncIterator[None]:
        """Hold the gate to run a gated body, the current admitted work or supervisor recorded as its driver.

        :meth:`run` holds it around every reload body; a body is never run under it directly,
        so every body runs on the serving loop.
        """
        async with hold_recorded(self._lock.held()) as (party, _held):
            party.drive()
            self._reloading = True
            try:
                yield
            finally:
                self._reloading = False

    @asynccontextmanager
    async def synchronized(self) -> AsyncIterator[None]:
        """Hold the gate without driving a reload: wait one out, or read under the lock.

        Use ``async with reload_gate.synchronized(): ...``.
        """
        async with hold_recorded(self._lock.held()):
            yield

    async def wait_out(self) -> bool:
        """Wait until no reload holds the gate; ``False``, with nothing waited for, in the reload's own work.

        The body holding the gate awaits its own work (a reload handler), so that work waiting for
        the gate would end neither.
        """
        if self._running_body is not None and _body_mark.get() is self._running_body:
            return False
        async with self.synchronized():
            return True

    def step_context(self) -> contextvars.Context:
        """The context of a step the running reload body awaits: no request's, but still that body's own work.

        The fork gate's :meth:`~tai42_kit.fork_gate.ForkGate.rebuild_context`, carrying which body
        the step belongs to.
        """
        context = fork_gate.rebuild_context()
        context.run(_body_mark.set, _body_mark.get())
        return context

    @property
    def reloading(self) -> bool:
        """Whether a reload body holds the gate: a :meth:`run` body rewriting env, caches, modules or registries.

        A plain attribute read that never touches a loop, so a route entry check is safe from
        any loop and thread. False while a holder only waits a reload out or reads under the
        lock (:meth:`synchronized`).
        """
        return self._reloading

    async def run(self, fn: Callable[[], Awaitable[T]], *, reimports: bool) -> T:
        """Hold the reload lock and await the reload body ``fn`` on the serving loop.

        The lock is held through :meth:`driving`, on the calling loop and in the caller's
        context. The body runs on the serving loop
        (:func:`~tai42_skeleton.app.lifecycle.state.run_on_serving_loop`), whatever loop
        the door is driven from, in the caller's context; its result and its exception reach
        the caller, and a cancelled caller cancels it. The lock and the fork gate are released
        only after the body has ended on the serving loop, a cancelled body's cleanup included,
        so one reload body runs at a time and a re-importing body stays inside the fork gate
        until it is done.

        ``reimports`` declares whether ``fn`` pops and re-imports the manifest modules.
        Only then is the fork gate taken (``fork_gate.exclusive_async``) around ``fn``
        itself, so it spans the whole body; the gate's hold is kept by a holder thread of
        its own, so the loop keeps running while the gate waits for job spans to drain, and
        the body runs marked as the hold's own work. A non-re-importing body (an MCP
        re-probe/rebind) must NOT hold it: it would stall a forking backend's jobs for the
        probe's duration to guard against a race it cannot cause. Required, never
        defaulted — adding a door is a decision about the fork gate.
        """
        from tai42_skeleton.app.instance import bound_serving_loop
        from tai42_skeleton.app.lifecycle.state import run_on_serving_loop

        async with self.driving():
            self._running_body = object()
            mark = _body_mark.set(self._running_body)
            try:
                if reimports:
                    async with fork_gate.exclusive_async(timeout=FORK_QUIESCE_SECONDS):
                        return await run_on_serving_loop(bound_serving_loop(), fn)
                return await run_on_serving_loop(bound_serving_loop(), fn)
            finally:
                _body_mark.reset(mark)
                self._running_body = None

    def reset_after_fork(self) -> None:
        """Start a forked child with the gate free: it inherits no hold of the parent's."""
        self._lock.reset_after_fork()
        self._reloading = False
        self._running_body = None

    def reject_response(self) -> JSONResponse:
        """Return the retriable 503 a gated route serves while a reload body holds the gate.

        Explicit and loud so a client/CLI can branch on ``reloading``.
        """
        return JSONResponse(
            {"error": REJECT_MESSAGE, "reloading": True},
            status_code=503,
            headers={"Retry-After": "5"},
        )


# The one process-wide gate. Routers import this singleton and check
# ``reload_gate.reloading`` at entry; reload callers await ``reload_gate.run(...)``.
reload_gate = ReloadGate()
os.register_at_fork(after_in_child=reload_gate.reset_after_fork)
