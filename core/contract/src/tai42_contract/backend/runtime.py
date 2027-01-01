"""One launchable runtime of an execution backend.

``Backend.launch`` receives a subcommand and its options; this module declares
what ONE such subcommand is, so the vendor binding answers only "how MY engine
starts, drains, and recycles" while the host owns readiness gating, signal
wiring, drain-on-cancel, pool turnover and the liveness signal. Declarations
only — every default body either raises (a declaration the binding did not
honor) or does nothing — plus the progress seam the host binds and a loop
runtime reports through.
"""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Final, Protocol, Self

from pydantic import BaseModel

logger = logging.getLogger(__name__)


class ExecutionMode(StrEnum):
    """How a runtime's run body must be driven."""

    on_loop = "on_loop"
    """The run body is a coroutine driven by the serving loop."""

    worker_thread = "worker_thread"
    """The run body blocks; the host runs it on a dedicated daemon thread and the serving loop runs on."""

    inline = "inline"
    """The run body blocks the serving loop and the host wires nothing.

    Nothing of the host runs while it does, so the process holds no census row, takes no reload or
    recycle, and stops as its engine stops on the process's signals. A runtime that must be a fleet
    member declares ``worker_thread``."""


CONSUMING_RUNTIME: Final[str] = "worker"
"""Canonical launch-subcommand name of the runtime that pulls queued work.

The host exports the resolved manifest into the env only for this runtime: the
CLI sniffs argv BEFORE the plugin module is imported, so it cannot ask the
backend. A backend that names its consuming runtime anything else does not get
the manifest export."""


PROCESS_PRELUDE_ENV: Final[str] = "TAI_PROCESS_PRELUDE"
"""The environment variable naming the process prelude the running process was started with.

The host's entry sets it once it has run the prelude, before it imports anything else
(:attr:`BackendRuntime.process_prelude`); the launch compares it with the prelude the selected
runtime declares."""


class ProcessPreludeRequired(RuntimeError):  # noqa: N818 - a public signal the host answers by starting again with the prelude, not an error
    """The selected runtime declares a process prelude this process was not started with.

    Raised by the launch before anything of the runtime starts. The host answers it by starting
    the process again with the prelude run first; :attr:`prelude` names it.
    """

    def __init__(self, prelude: str) -> None:
        """Name the ``module:callable`` prelude the process must be started with."""
        super().__init__(
            f"this runtime must run in a process started with the process prelude {prelude!r}, "
            f"run before any other import; this process was not ({PROCESS_PRELUDE_ENV} names no such prelude)"
        )
        self.prelude = prelude


class FleetOpEffect(StrEnum):
    """What applying a worker-bus op changed in this process — the vocabulary a post-apply handler decides on."""

    registry = "registry"
    """This process's tool registry changed."""

    templates = "templates"
    """This process's compiled-template cache was dropped."""


class FleetOpApplied(BaseModel, frozen=True):
    """A worker-bus op that applied in this process, as a post-apply handler receives it.

    ``effects`` is what the op changed here (empty for a query or a process exit); a handler
    decides on it, never on ``op``, which names the op for logs and a turnover reason.
    ``budget`` is the seconds left before the publisher's report cut, measured from this
    process's receipt of the op; a post-apply obligation that cannot finish within it must raise.
    """

    op: str
    effects: frozenset[FleetOpEffect]
    budget: float


@dataclass(frozen=True)
class ProgressLiveness:
    """The process is alive while its engine loop keeps reporting progress.

    The host binds a reporter before ``build`` (:meth:`BackendRuntime.bind_progress`); the
    runtime calls :meth:`BackendRuntime.report_progress` from inside its loop on every pass.
    """


@dataclass(frozen=True)
class HttpLiveness:
    """The process is alive while its HTTP server answers ``GET path`` with a success status on the port it serves.

    ``path`` is absolute (starts with ``/``) and needs neither a session nor data from a backing
    store, so the answer depends on the server alone; a process whose every route sits behind
    credentials (basic auth) needs them on the probe too.
    """

    path: str


Liveness = ProgressLiveness | HttpLiveness
"""How a backend process signals it is alive: by its loop's progress, or by its HTTP server."""


class ProgressReporter(Protocol):
    """The host's receiver of a loop runtime's progress reports.

    ``next_within`` is a positive number of seconds. A loop whose own interval is zero (it passes
    again without sleeping) promises a fixed positive floor instead: its engine's own floor for the
    wait, where the engine has one, else a bound its next pass returns within.
    """

    def __call__(self, *, next_within: float) -> None:
        """Record one pass of the loop, whose next pass is due within ``next_within`` seconds."""
        ...


class BackendRuntime(ABC):
    """ONE launchable runtime of an execution backend, named by its launch subcommand.

    The vendor binding answers only "how MY engine starts, drains, and
    recycles"; readiness gating, signal wiring, the drain on cancellation, pool
    turnover and the liveness signal belong to the host base that drives this
    object, for every runtime that does not block the loop. The runtime declares
    which liveness it has (:attr:`liveness`), and a progress runtime reports from
    its own loop.

    A runtime runs only on the objects its :meth:`build` produced. The host re-imports the
    package a runtime comes from on every config reload, so that the package's registrations
    re-fire into the new configuration, and a reload can land between :meth:`build` and the run
    body as well as during it. The runtime is a process-lifetime object and stays whole across
    those re-imports: it holds what it built and never resolves its own objects again through
    the import system. It hands its engine the objects themselves wherever the engine's interface
    takes an object; it imports nothing of its own package after :meth:`build`; the state its
    engine reads lives on the objects it built, never in its package's module globals; and it
    connects receivers to an engine's process-wide signals from :meth:`build`, never at import.

    Where an engine's interface takes only an import path (a setting that names a class, a stored
    job that names its function), the engine resolves that name itself, possibly after a reload,
    and so may reach the re-imported copy. An object handed over by name therefore keeps no state
    of its own: it reads what it needs from its arguments, from the objects the build produced
    that the engine passes it, or from the process environment, so the re-imported copy behaves
    as the built one.
    """

    name: ClassVar[str]
    """The launch subcommand that selects this runtime."""

    mode: ClassVar[ExecutionMode]
    """How the host must drive the run body."""

    consumes_work: ClassVar[bool] = False
    """True when this runtime pulls queued work: the host exports the manifest to the
    runtime named :data:`CONSUMING_RUNTIME`, its liveness is its loop, and a
    persisting pool belongs to one."""

    pool_turnover_required: bool = False
    """True when work executes in worker processes that PERSIST ACROSS JOBS and
    therefore hold a snapshot of this process's tool registry: a registry
    mutation does not reach them, so the pool must be turned over. False for a
    runtime that runs work in-process, and for one that spawns a fresh child per
    job (the next child inherits the mutation).

    Declared per class like the rest, but deliberately NOT a ``ClassVar``: a
    launch option can decide whether this engine's pool persists, so an instance
    may set it. The host therefore reads it off the live runtime."""

    process_prelude: str | None = None
    """The ``module:callable`` the process must have run before any other import, or ``None``.

    Declared by a runtime whose engine reshapes the interpreter's blocking primitives (its
    threads, locks, sockets and sleeps) and so must do it before any other module has bound
    them. The host's entry runs it, with no arguments, first thing in a fresh process, and the
    launch refuses a runtime whose prelude this process was not started with
    (:class:`ProcessPreludeRequired`). Not a ``ClassVar``, like :attr:`pool_turnover_required`:
    a launch option can decide it, so the host reads it off the live runtime."""

    liveness: ClassVar[Liveness]
    """How this process signals it is alive. REQUIRED: the host refuses a runtime without it.

    A consuming runtime declares :class:`ProgressLiveness`: what it is alive for is consuming,
    and its loop is what consumes. An HTTP server declares :class:`HttpLiveness` with the path
    an orchestrator's HTTP probe requests."""

    _progress: ProgressReporter | None = None

    # -- liveness ------------------------------------------------------------

    def bind_progress(self, report: ProgressReporter) -> None:
        """Bind the host's progress reporter: once, before :meth:`build`. A second bind raises ``RuntimeError``."""
        if self._progress is not None:
            raise RuntimeError(f"{type(self).__name__} already has a progress reporter bound")
        self._progress = report

    def report_progress(self, *, next_within: float) -> None:
        """Report one pass of this runtime's engine loop and promise the next one within ``next_within`` seconds.

        Called from inside the loop on every pass, idle or busy, from any thread. ``next_within``
        is the loop's own sleep or poll bound for the pass that follows; the probe judges this
        process against it, so a loop that stops passing stops reporting and is seen as such.
        Raises ``RuntimeError`` when no reporter is bound (a runtime driven without the host's
        binding, or one that declares :class:`HttpLiveness`) and ``ValueError`` when
        ``next_within`` is not positive.
        """
        if self._progress is None:
            raise RuntimeError(f"{type(self).__name__} reported progress with no reporter bound")
        if not (math.isfinite(next_within) and next_within > 0):
            raise ValueError(f"next_within must be positive seconds, got {next_within!r}")
        self._progress(next_within=next_within)

    # -- construction --------------------------------------------------------

    @classmethod
    @abstractmethod
    def from_args(cls, args: Sequence[str]) -> Self:
        """Parse this runtime's own options and return the runtime.

        Strict — an unknown option aborts the launch loudly. Parses only; starts
        nothing.
        """

    async def build(self) -> None:
        """Construct engine objects.

        Runs BEFORE the readiness gate — building is not consuming — and before any
        run body. Default: nothing to build.

        What it builds is everything the run body and the stop path use: a config reload
        re-imports this runtime's package after it returns (see the class docstring).

        Concrete rather than abstract: a runtime whose engine object is built by
        ``from_args`` alone must not be forced to declare an empty override.
        """
        return

    # -- running -------------------------------------------------------------

    async def run_on_loop(self) -> None:
        """Consume until stopped, driven by the serving loop.

        REQUIRED iff ``mode`` is ``on_loop``.
        """
        raise NotImplementedError(f"{type(self).__name__} declares mode=on_loop but implements no run_on_loop")

    def run_blocking(self) -> None:
        """Consume until stopped, blocking the calling thread.

        REQUIRED iff ``mode`` is ``worker_thread`` or ``inline``.
        """
        raise NotImplementedError(f"{type(self).__name__} declares a blocking mode but implements no run_blocking")

    # -- stopping ------------------------------------------------------------

    def request_drain(self) -> None:
        """Make the run body RETURN.

        A consumer stops taking work and lets in-flight work finish; a scheduler
        ends at its next pass; a server stops serving.

        Called from the loop thread — while a ``worker_thread`` body runs on
        another thread — so it MUST NOT block and MUST NOT touch
        main-thread-only APIs (``signal.signal`` above all: the host owns the
        process's signal disposition and a vendor rebind destroys it).

        MUST BE IDEMPOTENT: the host calls it on signal AND again on the
        cancellation path. Escalation belongs to :meth:`request_terminate`,
        never to a second ``request_drain``.

        REQUIRED iff ``mode`` is not ``inline``. An inline body is never asked: its
        engine owns its stop.
        """
        raise NotImplementedError(
            f"{type(self).__name__} implements no request_drain: the host cannot ask its run body to return"
        )

    @property
    def drain_window(self) -> float:
        """The longest the run body may take to return after :meth:`request_drain`, in seconds.

        Beyond the host's own margin: a consumer's job budget, a scheduler's longest
        sleep between passes. Read at call time, so a settings change applies to the
        next stop.

        REQUIRED iff ``mode`` is not ``inline``.
        """
        raise NotImplementedError(f"{type(self).__name__} implements no drain_window: the host cannot bound its stop")

    def request_terminate(self) -> None:
        """Cold stop: abandon in-flight work now. Called on a repeated signal.

        Default: report that this runtime declares no cold stop and let the warm
        drain continue — the supervisor's kill is the backstop.
        """
        logger.warning("%s declares no cold stop; the warm drain continues", type(self).__name__)

    # -- capability-conditional ----------------------------------------------

    async def turn_over_pool(self, *, reason: str, budget: float) -> None:
        """Replace every worker that predates the mutation named by ``reason``, and CONFIRM it.

        On return, no pre-mutation worker may take new work; one still finishing the
        job it holds exits after it, and is not waited for. Raise loudly if it
        cannot be confirmed within ``budget`` seconds — the
        caller is inside a fleet-op apply, and a raise makes that op report
        ``failed`` rather than a false ``applied``.

        Called from the fleet-op hook, which the host wires BEFORE :meth:`build`
        so an op landing during a long boot is not missed. So this may run before
        the engine objects exist, and it runs CONCURRENTLY with the run body once
        they do. A no-op is the correct answer whenever there is no pool yet, or
        the live pool turns out not to hold a snapshot: the workers that do not
        exist cannot be stale, and the next ones are built after the mutation.

        REQUIRED iff ``pool_turnover_required``.
        """
        raise NotImplementedError(f"{type(self).__name__} requires pool turnover but implements no turn_over_pool")

    # -- teardown ------------------------------------------------------------

    async def aclose(self) -> None:
        """Release engine resources once the run body is done with them.

        Always awaited, on every exit path. Default: nothing to release.

        The run body has normally LEFT by then, but there is one exception the
        binding has to survive: a body that has not returned within its
        :attr:`drain_window` and the host's margin is abandoned where it is (the
        host reports this) and teardown runs anyway. Release what can be released
        without assuming the body let go.

        Concrete rather than abstract: a runtime that owns no resource must not
        be forced to declare an empty override.
        """
        return
