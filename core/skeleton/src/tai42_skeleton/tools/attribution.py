"""The generic run-attribution deposit seam + the attribution-wrap helper.

Every run's trace is tagged with its identity at the SAME seams the turn budget is armed
at — never a subset — because no single seam sees every run. This module owns the ambient
:class:`~tai42_contract.monitoring.RunAttribution` deposit (a ContextVar, mirroring the
execution-identity discipline) and the wrap helper that ENTERS
``attribute_run(writer, attribution)`` around the drive at each seam. The platform
interprets NOTHING the attribution carries.

A task created inside :func:`run_attribution` runs on a COPY and keeps the attribution for
its lifetime, exactly like the execution identity. A background run that detaches as a fresh
root inherits no such copy and rebinds the attribution its spawner captured, so its re-dispatch
stays attributed without depending on an inherited context.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from tai42_contract.monitoring import RUN_VERSION_METADATA_KEY, RunAttribution, attribute_run

if TYPE_CHECKING:
    from tai42_contract.monitoring import MonitoringWriter

logger = logging.getLogger(__name__)

_current_run_attribution: ContextVar[RunAttribution | None] = ContextVar("tai42_current_run_attribution", default=None)


class _PresetStamp:
    """Whether a run's one preset stamp is taken, shared by every dispatch of the run, its tasks included."""

    taken = False


_run_preset_stamp: ContextVar[_PresetStamp | None] = ContextVar("tai42_run_preset_stamp", default=None)


@contextmanager
def _one_preset_stamp() -> Iterator[_PresetStamp]:
    """The open run's preset stamp; with no run open, one of its own for the block."""
    held = _run_preset_stamp.get()
    if held is not None:
        yield held
        return
    stamp = _PresetStamp()
    token = _run_preset_stamp.set(stamp)
    try:
        yield stamp
    finally:
        _run_preset_stamp.reset(token)


def get_run_attribution() -> RunAttribution | None:
    """The attribution deposited for the current run, or ``None`` when none is set."""
    return _current_run_attribution.get()


def set_run_attribution(attribution: RunAttribution | None) -> Token[RunAttribution | None]:
    """Bind ``attribution`` as the current run's attribution and return a restore token.

    Pass the returned token to :func:`reset_run_attribution` to restore the previous value.
    """
    return _current_run_attribution.set(attribution)


def reset_run_attribution(token: Token[RunAttribution | None]) -> None:
    """Restore the attribution to the value captured in ``token`` by the matching :func:`set_run_attribution` call."""
    _current_run_attribution.reset(token)


@contextmanager
def run_attribution(attribution: RunAttribution) -> Iterator[None]:
    """Deposit ``attribution`` as the ambient run attribution for the wrapped block, resetting it in a ``finally``.

    A task created inside the block inherits it on a copy.
    """
    token = set_run_attribution(attribution)
    try:
        yield
    finally:
        reset_run_attribution(token)


@contextmanager
def _safe_attribution_scope(writer: MonitoringWriter, attribution: RunAttribution) -> Iterator[None]:
    """Enter ``attribute_run`` around the drive, but NEVER let a monitoring-writer fault break the run.

    Observability must not break the operation it observes. A writer that faults — an
    off-contract ``trace_attributes`` signature (a ``TypeError`` at call binding, which
    lands BEFORE the writer's own enter/exit guard runs), or an exception on enter or
    exit — is logged LOUDLY and the run continues UNattributed. The fault is surfaced in
    logs (never swallowed silently) and is never converted into the run's own failure.
    The body's OWN exception always propagates unchanged.
    """
    cm = None
    try:
        cm = attribute_run(writer, attribution)
        cm.__enter__()
    except Exception:
        logger.warning(
            "run attribution: the monitoring writer raised entering the trace scope; "
            "continuing the run UNattributed (observability must not break a run)",
            exc_info=True,
        )
        cm = None
    if cm is None:
        yield
        return
    try:
        yield
    finally:
        try:
            cm.__exit__(None, None, None)
        except Exception:
            logger.warning(
                "run attribution: the monitoring writer raised exiting the trace scope; ignored",
                exc_info=True,
            )


@contextmanager
def stamp_run_attribution() -> Iterator[None]:
    """Wrap the drive in the ambient attribution's trace scope, when one is deposited, and open its one preset stamp.

    Reads :func:`get_run_attribution`; when present, enters the attribution scope around
    the drive so its spans are created INSIDE it; when absent, yields without wrapping.
    Genuinely fail-safe: the scope is entered through :func:`_safe_attribution_scope`, so
    a monitoring-writer fault (off-contract or erroring) is logged loudly and the run
    continues UNattributed — a broken writer can never break a run. It NESTS harmlessly:
    an inner seam re-entering the scope around an already-attributed drive does not
    corrupt the trace. The outermost drive's one preset stamp
    (:func:`stamp_preset_attribution`) is shared by every drive inside it.
    """
    with _one_preset_stamp():
        attribution = get_run_attribution()
        if attribution is None:
            yield
            return
        from tai42_skeleton.monitoring import get_monitoring

        with _safe_attribution_scope(get_monitoring().writer, attribution):
            yield


@contextmanager
def stamp_preset_attribution(preset_name: str, version: int) -> Iterator[None]:
    """Layer a REGISTERED preset's identity onto the ambient run trace, once per run.

    Merges the preset ``tags`` (``preset:{name}``, ``preset-v:{version}``) and
    ``metadata`` (``preset_name``, ``preset_version``) onto whatever run attribution
    the door already deposited — ``attribute_run`` re-enters ``trace_attributes``,
    which the backend MERGES onto the ambient trace (tags append+dedup, metadata
    unions), so the base attribution is preserved and the preset dimensions are
    added. The version also rides :data:`RUN_VERSION_METADATA_KEY` so a backend with
    a native version dimension (langfuse) lifts it onto the trace ROOT.

    Stamps the run's FIRST preset dispatch only: every later one, nested in it or
    after it, yields unwrapped, so the root trace carries one preset's tags and version.
    Genuinely fail-safe: the scope is entered through :func:`_safe_attribution_scope`, so
    a monitoring-writer fault is logged loudly and the run continues unattributed rather
    than failing. Only a REGISTERED preset reaches here; a draft/inline run is never
    stamped (absent = draft, never ``preset-v:draft``).
    """
    with _one_preset_stamp() as stamp:
        if stamp.taken:
            yield
            return
        stamp.taken = True
        from tai42_skeleton.monitoring import get_monitoring

        attribution = RunAttribution(
            tags=[f"preset:{preset_name}", f"preset-v:{version}"],
            metadata={
                "preset_name": preset_name,
                "preset_version": str(version),
                RUN_VERSION_METADATA_KEY: str(version),
            },
        )
        with _safe_attribution_scope(get_monitoring().writer, attribution):
            yield
