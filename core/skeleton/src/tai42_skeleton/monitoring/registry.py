"""Process-global registry for the monitoring backend.

Access is a free global (``get_monitoring()``), not hung off the app:
monitoring is foundational infra below the app, most emit sites have no app
handle, and the framework's own internals emit (so they cannot import the app
to reach it).

Monitoring is optional: with no plugin registered, ``get_monitoring()`` returns
a shared ``NoOpMonitoring`` default — there is exactly one place a real backend
is installed, the ``@tai42_app.monitoring.register_monitoring`` plugin, mirroring how
backend/template register. Callers never seed the no-op themselves.

The registered backend is plain process memory: a forked worker child inherits
it across ``fork()``, so ``get_monitoring()`` keeps working post-fork —
``init_monitoring()`` is not re-called per child. Only the inner vendor client
dies on fork; the writer's ``shutdown()`` evicts and rebuilds it.

A reload replaces the backend while runs are in progress. Each run holds the backend it
started on until it ends (:func:`hold_backend_for_run`), and a replaced backend is shut down
only once no run holds it, so a run's whole trace is written to one place.
"""

from __future__ import annotations

import logging
import threading
import typing
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.monitoring import Monitoring, MonitoringReader, MonitoringWriter, TraceContext
from tai42_kit.registry import StagedSlot

from tai42_skeleton.monitoring.health_watch import activate_export_health, deactivate_export_health
from tai42_skeleton.monitoring.noop import NoOpMonitoring

logger = logging.getLogger(__name__)

# The COMMITTED live backend ``get_monitoring()`` serves. An epoch build stages its own
# backend WITHOUT touching the live one, so a failed build never tears down the live
# monitoring backend; a build that registers no monitoring module stages the no-op default.
_BACKEND: StagedSlot[Monitoring] = StagedSlot()
_noop_default: Monitoring | None = None
# The number of the live backend, one more at each replacement, and the replaced backends not yet
# shut down by the number each had. A run's context holds the number alone, so a context that
# outlives its run keeps no replaced backend in memory.
_live_number = 0
_still_running: dict[int, Monitoring] = {}
# The backends replaced since the last retire took them (:func:`take_replaced_backends`).
_replaced: list[Monitoring] = []
# The holds of the runs in progress on each backend, and the replaced backends to shut down once
# theirs have ended, both by number. Runs end on several threads: a run drops its hold before it
# looks for the number in ``_to_shut_down``, and a retire files the number there before it looks
# for holds, so one of the two finds the backend free, and only one takes it off ``_still_running``.
_holds: dict[int, set[BackendHold]] = {}
_to_shut_down: set[int] = set()
_run_backend: ContextVar[int | None] = ContextVar("run_monitoring_backend", default=None)


def _default_backend() -> Monitoring:
    """The process's one no-op backend, served when none is registered."""
    global _noop_default
    if _noop_default is None:
        _noop_default = NoOpMonitoring()
    return _noop_default


def _live_backend() -> Monitoring:
    """The committed backend, the no-op one when none is registered."""
    backend = _BACKEND.current()
    return backend if backend is not None else _default_backend()


def _check_backend(backend: Monitoring) -> None:
    """Refuse a backend whose writer or reader lacks a member of its contract protocol, naming the members."""
    for face, protocol, label in (
        (backend.writer, MonitoringWriter, "writer"),
        (backend.reader, MonitoringReader, "reader"),
    ):
        missing = sorted(m for m in typing.get_protocol_members(protocol) if not hasattr(face, m))
        if missing:
            raise TypeError(
                f"monitoring backend {type(backend).__qualname__}: its {label} {type(face).__qualname__} lacks "
                f"{', '.join(missing)} of the {protocol.__name__} protocol"
            )


def _activate_if_promoted(previous: Monitoring | None) -> None:
    """Count the live backend's export health when it is a backend other than ``previous``."""
    current = _BACKEND.current()
    if current is not None and current is not previous:
        activate_export_health(current.writer)


def init_monitoring(backend: Monitoring) -> None:
    """Register the monitoring backend, installed by a monitoring plugin.

    Installed via ``@tai42_app.monitoring.register_monitoring``. During an epoch
    build (staging) the backend is STAGED, not activated: the live
    backend keeps serving, so a failed build leaves it
    running. At boot (no staging) it is activated immediately — shutting down any
    previously-installed backend's writer first so its background flush thread / vendor
    client is not leaked. A backend whose writer or reader lacks a protocol member is
    refused first (``TypeError``), staged or not. An activated recording writer has its
    export health counted from then on.
    """
    _check_backend(backend)
    previous = _BACKEND.current()
    _BACKEND.set(backend)
    if previous is not None and _BACKEND.current() is not previous:
        previous.writer.shutdown()
    _activate_if_promoted(previous)


def begin_staging() -> None:
    """Open monitoring staging: subsequent ``init_monitoring`` calls stage rather than activate.

    The live backend keeps serving. The no-op default is staged until the build registers a
    backend, so a build that names no monitoring module records nothing.
    """
    _BACKEND.begin()
    _BACKEND.set(_default_backend())


def commit_staging() -> None:
    """Activate the build's backend: the one it registered, else the no-op default.

    The previous live backend is not shut down here, since the runs in progress still write to
    it: it is kept for the retire of the generation it served (:func:`take_replaced_backends`).
    The activated backend's export health is counted from then on. A no-op when no build staged.
    """
    global _live_number
    previous = _live_backend()
    _BACKEND.commit()
    if _live_backend() is not previous:
        _still_running[_live_number] = previous
        _replaced.append(previous)
        _live_number += 1
    _activate_if_promoted(previous)


def take_replaced_backends() -> list[Monitoring]:
    """Hand over the backends replaced since the last call; the caller shuts them down (:func:`shut_down_backends`)."""
    taken = _replaced.copy()
    _replaced.clear()
    return taken


def shut_down_backends(backends: Sequence[Monitoring]) -> None:
    """Shut down each replaced backend's writer once the last run that holds it has ended; return at once.

    A writer's shutdown exports what it still holds and blocks on its collector, so it runs on a
    thread of its own, a daemon: a collector that hangs holds neither the serving loop nor the
    process's exit. A failure is logged.
    """
    for backend in backends:
        # The no-op backend may have been replaced several times: each time it stands under one number more.
        running = list(_still_running.items())
        number = next(n for n, kept in running if kept is backend and n not in _to_shut_down)
        _to_shut_down.add(number)
        _shut_down_if_free(number)


def flush_replaced_backends() -> None:
    """Export what the replaced backends not yet shut down still hold, as the process stops."""
    for backend in list(_still_running.values()):
        backend.writer.flush()


def _shut_down_if_free(number: int) -> None:
    """Shut down the backend filed under ``number`` where a retire handed it over and no run holds it."""
    if number not in _to_shut_down or _holds.get(number):
        return
    backend = _still_running.pop(number, None)
    if backend is None:
        return
    _to_shut_down.discard(number)
    _holds.pop(number, None)
    threading.Thread(
        target=_shut_down_writer, args=(backend.writer,), name="tai42-monitoring-shutdown", daemon=True
    ).start()


class BackendHold:
    """One run's hold on the backend it writes its trace to."""

    def __init__(self, number: int) -> None:
        """Hold the backend of ``number``."""
        self._number = number
        _holds.setdefault(number, set()).add(self)

    def release(self) -> None:
        """End the hold: the run ended, or it is no work that ends by itself. A second call is a no-op."""
        _holds.get(self._number, set()).discard(self)
        _shut_down_if_free(self._number)


def hold_backend_for_run() -> BackendHold:
    """Bind the current context, and every task spawned from it, to the live backend for the run it carries.

    A context already bound to a backend still running stays on it: the work belongs to the run
    that spawned it. The caller releases the returned hold when the run ends.
    """
    number = _run_backend.get()
    if number is None or number not in _still_running:
        number = _live_number
    _run_backend.set(number)
    return BackendHold(number)


@contextmanager
def backend_held_for_run() -> Iterator[BackendHold]:
    """Hold one backend for the run the body is (:func:`hold_backend_for_run`), its context's binding ended with it."""
    token = _run_backend.set(_run_backend.get())
    hold = hold_backend_for_run()
    try:
        yield hold
    finally:
        hold.release()
        _run_backend.reset(token)


def _shut_down_writer(writer: MonitoringWriter) -> None:
    try:
        writer.shutdown()
    except Exception:
        logger.exception("shutting down a replaced monitoring backend failed")


def abort_staging() -> None:
    """Drop the staged backend on a failed build — the live backend was never touched."""
    _BACKEND.abort()


def register_monitoring(builder=None):
    """Decorator installing the process monitoring backend — the ``app.monitoring`` facet body.

    Selected by the manifest ``monitoring_module``. A monitoring plugin decorates a
    zero-arg callable
    that returns a ``Monitoring``; it is built and installed via
    ``init_monitoring``, replacing the no-op default. One provider per process,
    last registration wins. The skeleton never names a concrete vendor — the
    plugin is selected purely by the manifest.
    """
    if builder:
        return register_monitoring()(builder)

    def decorator(fn):
        init_monitoring(fn())
        return fn

    return decorator


def reset_monitoring() -> None:
    """Clear any registered backend so ``get_monitoring()`` falls back to the no-op default.

    For test isolation: a test that installs its own recording backend resets
    here (typically via an autouse fixture) so it cannot leak into the next test.
    Not a production path — a real backend is registered once via the monitoring
    plugin.
    """
    _BACKEND.reset()
    _replaced.clear()
    _still_running.clear()
    _holds.clear()
    _to_shut_down.clear()
    deactivate_export_health()


def get_monitoring_staged() -> Monitoring:
    """The backend of the generation being built, the no-op default until it registers one, else the committed one.

    Serve-time reads use :func:`get_monitoring` (committed only).
    """
    staged = _BACKEND.staged_or_current()
    return staged if staged is not None else get_monitoring()


def get_monitoring() -> Monitoring:
    """Return the registered backend, or a shared no-op default if none is set.

    Inside a run that a reload crossed, the backend the run started on.

    Monitoring being absent is a valid 'disabled' state, not a failure: with nothing
    registered the process-wide ``NoOpMonitoring`` (writes do nothing, reads return empty)
    is served. A real backend registered via ``init_monitoring`` replaces it. Callers never
    have to initialize monitoring.
    """
    number = _run_backend.get()
    held = None if number is None else _still_running.get(number)
    return _live_backend() if held is None else held


def current_trace_parent() -> TraceContext | None:
    """The live span's trace and span ids as one parent context, or ``None`` when no span is live."""
    writer = get_monitoring().writer
    trace_id = writer.current_trace_id()
    parent_span_id = writer.current_span_id()
    if not trace_id or not parent_span_id:
        return None
    return TraceContext(trace_id=trace_id, parent_span_id=parent_span_id)
