"""Supervisor lifecycle and the per-worker concurrency-slot accounting for tool runs.

A supervisor wraps each run: it keeps the run's liveness key, record and index entries
alive while the tool runs, writes the terminal record when the tool returns or raises, and in
``finally`` cancels the liveness refresher. Spawned tasks are held so the event
loop keeps a strong reference and each is tagged with the epoch that admitted its
run, so an epoch retire drains only that generation's in-flight runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tai42_contract.access_control import (
    acting_principal,
    caller_may_read_secrets,
    reset_request_secret_capability,
    set_request_secret_capability,
)
from tai42_contract.app import tai42_app
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.secrets import mask_secrets
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run
from tai42_kit.utils.error_text import error_text
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

import tai42_skeleton.operations.tool_runs as _pkg
from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.interactions.origin import reset_interaction_origin, set_interaction_origin
from tai42_skeleton.interactions.terminal_failure import FAILED_TERMINAL_MESSAGE, failed_outcome_detail
from tai42_skeleton.routers.tool_runs_settings import tool_runs_store_configured
from tai42_skeleton.runs.chokepoint import collect_resumed_interactions
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.attribution import get_run_attribution, reset_run_attribution, set_run_attribution
from tai42_skeleton.tools.run_admission import detached_submit_run
from tai42_skeleton.tools.run_value import ToolResultEncodingError, find_unencodable_place
from tai42_skeleton.utils.finite_json import finite_json

from .models import _DEFAULT_CANCEL_REASON, _FAILED, _PARKED, _SUCCEEDED
from .store import ToolRunStore

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    from tai42_contract.interactions import VisitOutcome
    from tai42_contract.monitoring import RunAttribution
    from tai42_contract.states import StateContext

    from tai42_skeleton.authz.identity import CallerIdentity

logger = logging.getLogger(__name__)

# The ``operations.tool_runs`` package this submodule belongs to. A door reads every
# package-alias seam symbol (``client_ctx``, ``tool_runs_settings``, ``_now`, …) and the
# homed ``_ACTIVE_RUNS`` counter THROUGH this alias at call time, so a test's
# ``setattr(operations.tool_runs, …)`` on this same generation's package takes effect.
# Bound to THIS generation's package (reload re-imports each submodule, re-binding it).


# The spawned supervisor tasks are held here so the event loop keeps a strong
# reference (``asyncio`` only holds a weak one) — a dropped task would be
# garbage-collected mid-run. Each task removes itself on completion. Every task is
# tagged with the serving epoch that ADMITTED its run, so an epoch retire drains only
# that generation's in-flight runs and never a run admitted on the fresh epoch.
_SUPERVISORS: set[asyncio.Task[None]] = set()
_SUPERVISOR_EPOCH: dict[asyncio.Task[None], int] = {}

# Every supervisor task a drain cancelled, with the drain's reason. Written right before the
# drain's cancel, so a ``run_recorded`` awaiting a marked supervisor knows a drain (not the
# tool's own ``CancelledError``) ended it. The weak keys drop an entry once its task is gone.
_DRAINED: weakref.WeakKeyDictionary[asyncio.Task[Any], str] = weakref.WeakKeyDictionary()


class ToolRunDrainedError(asyncio.CancelledError):
    """A drain (process shutdown or an epoch retire) cancelled the supervisor of the awaited run.

    Raised by :func:`run_recorded` in place of the plain ``CancelledError`` when the supervisor it
    awaited was marked by :func:`drain_supervisors`. It is a ``CancelledError``, so every awaiter
    that does not key on it behaves as for any cancel. ``reason`` is the drain's own reason.
    """

    def __init__(self, reason: str) -> None:
        """Carry the drain's ``reason``."""
        super().__init__(reason)
        self.reason = reason


# The enrolled supervisor whose run the current code belongs to. Set in the supervisor
# task's own context at enrollment, so every task the run spawns (an agent's tool node
# runs each tool call in a child task) carries it too. Held weakly: every snapshot of such a
# context keeps what the variable holds.
_running_supervisor: ContextVar[weakref.ref[asyncio.Task[None]] | None] = ContextVar("running_supervisor", default=None)


def reserve_active_slot(limit: int) -> bool:
    """Synchronously claim one of ``limit`` per-worker concurrency slots.

    Reads and increments the package-homed ``_ACTIVE_RUNS`` counter through the
    package object so the single mutable binding is shared with the submit door's
    reset patch. Check-and-increment is done with no ``await`` between the read and
    the ``+= 1``, so two concurrent submits cannot both pass the check on the single
    event loop. Returns ``False`` (no slot taken) when ``limit <= _ACTIVE_RUNS``.
    """
    if limit <= _pkg._ACTIVE_RUNS:
        return False
    _pkg._ACTIVE_RUNS += 1
    return True


def release_active_slot() -> None:
    """Return one concurrency slot to the pool.

    The ``-= 1`` the submit door's ``except`` and each supervisor's done-callback perform on the package-homed
    ``_ACTIVE_RUNS`` counter.
    """
    _pkg._ACTIVE_RUNS -= 1


def _enroll_supervisor(task: asyncio.Task[None]) -> None:
    """Register ``task`` in the drain registry and tag it with the epoch that ADMITTED its run.

    A whole-server drain cancels-and-awaits it and an epoch retire drains
    exactly this generation's runs — sequencing its terminal write ahead of the pooled
    clients' close. A ``None`` epoch (a loop-less unit context) tags nothing. ``task`` is
    enrolled before its first step, so its context is not yet entered and the run's own
    supervisor is set in it.
    """
    from tai42_skeleton.app.epoch import current_epoch_or_none

    context = task.get_context()
    context.run(_running_supervisor.set, weakref.ref(task))
    _SUPERVISORS.add(task)
    epoch = current_epoch_or_none()
    if epoch is not None:
        _SUPERVISOR_EPOCH[task] = epoch.number


def running_supervisor() -> tuple[asyncio.Task[Any], int] | None:
    """The enrolled supervisor whose run this code belongs to and the epoch number that admitted the run.

    Found in the supervisor's task and in every task its run spawned. ``None`` outside a
    run, once the run has finished (a task that outlived it acts for no run), or for a run
    no epoch tagged. The reload gate reads it to record a supervised run that drives a
    reload, so that generation's retire leaves it running.
    """
    ref = _running_supervisor.get()
    task = None if ref is None else ref()
    if task is None or task.done() or task not in _SUPERVISORS:
        return None
    epoch = _SUPERVISOR_EPOCH.get(task)
    return None if epoch is None else (task, epoch)


def _discard_supervisor(task: asyncio.Task[None]) -> None:
    """Drop the drain registry's strong reference and epoch tag for a finished supervisor.

    Reserves no ``_ACTIVE_RUNS`` slot to release — the caller that reserved one (the submit door) releases it in
    its own done-callback.
    """
    _SUPERVISORS.discard(task)
    _SUPERVISOR_EPOCH.pop(task, None)


@dataclass(frozen=True)
class _SupervisedRunContext:
    """The caller-derived facts a supervisor task rebinds for the run it drives.

    A supervisor runs the tool long after — and, for a background submit, in a fresh context
    detached from — the caller that spawned it, so the facts the run acts under cannot be read
    from an ambient scope at dispatch time. They are snapshotted in the spawning caller's context
    by :meth:`capture` and rebound at the top of :func:`_supervise`:

    * ``execution_identity`` — the bound identity the tool dispatch authorizes as, without what is the
      submitting request's alone, its mark and its sign-in details (``None`` when
      the caller bound none: an unauthenticated submit, or a rebuild that carried no authority);
    * ``secret_capable`` — whether the run may read host secrets (the ``action=secret`` fence),
      the capability the spawning caller carried;
    * ``run_attribution`` — the attribution the run's trace is tagged with (``None`` when none).

    The principal and key the run records are the rebound execution identity's.
    """

    execution_identity: CallerIdentity | None
    secret_capable: bool
    run_attribution: RunAttribution | None

    @classmethod
    def capture(cls) -> _SupervisedRunContext:
        """Snapshot the run-acting facts from the CURRENT (spawning caller's) context."""
        identity = get_execution_identity()
        return cls(
            execution_identity=None if identity is None else identity.past_request(),
            secret_capable=caller_may_read_secrets(),
            run_attribution=get_run_attribution(),
        )

    @contextmanager
    def bind(self) -> Iterator[None]:
        """Rebind the captured identity, secret capability and attribution for the wrapped block.

        The bound execution identity authorizes the run's tool dispatch, its secret-read
        capability opens or fences the ``action=secret`` primitives, and the attribution tags the
        run's trace — restored in a ``finally`` so nothing outlives the run.
        """
        with execution_identity_scope(self.execution_identity):
            secret_token = set_request_secret_capability(self.secret_capable)
            attribution_token = set_run_attribution(self.run_attribution)
            try:
                yield
            finally:
                reset_run_attribution(attribution_token)
                reset_request_secret_capability(secret_token)


async def _run_submitted(tool_name: str, arguments: dict[str, Any], extras: Mapping[str, Any]) -> Any:
    """Dispatch a background submit's tool as the submit's detached run, which its door starts as ``tool-submit``."""
    with detached_submit_run():
        return await tai42_app.tools.run_tool(
            tool_name, arguments, offload_sync=True, extras=extras, raise_failed_result=True
        )


def _spawn_supervisor(run_id: str, tool_name: str, arguments: dict[str, Any], submit_context: StateContext) -> None:
    """Detach the task that runs ``tool_name`` and persists its outcome, as a fresh root of execution.

    The task is a NEW root: it runs in a fresh context (:func:`spawn_root_task`) and inherits none
    of the submitting caller's ambient run scope. The facts the run acts under are captured HERE, in
    the submitting caller's context, and passed as ``acting_context`` so :func:`_supervise` can
    rebind them for the dispatch it makes long after the submitting fire released its binding — the
    bound execution identity that authorizes the dispatch and that the run records as its principal
    and key, whether that identity may read secrets, and the run attribution its trace carries (see
    :class:`_SupervisedRunContext`).

    ``submit_context`` is the submit door's :class:`StateContext` — its door, its named subject
    (``None`` when it named none) and its caller: the detached run runs under it, so a tool that
    async-parks indexes the park under that subject and a later run on the same subject finds and
    resumes it.
    """
    task = spawn_root_task(
        _supervise(
            run_id,
            tool_name,
            arguments,
            submit_context=submit_context,
            acting_context=_SupervisedRunContext.capture(),
        )
    )
    _enroll_supervisor(task)
    task.add_done_callback(lambda t: _on_supervisor_done(t, run_id, tool_name))


def _on_supervisor_done(task: asyncio.Task[None], run_id: str, tool_name: str) -> None:
    """Done-callback for a supervisor task: drop the strong reference AND surface a failure at completion time.

    The supervisor's inner ``try`` persists a tool that raises as a ``failed``
    record, but a failure BEFORE it (e.g. the ``client_ctx`` enter raising because
    Redis died after submit) escapes that guard — asyncio would then report it only
    via the nondeterministic 'never retrieved' message at GC. Logging it here with
    the ``run_id``/``tool_name`` makes it a timely, attributable signal. A
    cancellation (test teardown / shutdown) is the normal stop and stays silent.
    """
    _discard_supervisor(task)
    # Release the concurrency slot the submit door reserved for this run. Every
    # spawned supervisor reaches this callback exactly once, so the count returns
    # to the submit door's increment.
    release_active_slot()
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("tool-run %s (%s) supervisor task failed", run_id, tool_name, exc_info=exc)


async def _refresh_liveness_loop(
    r: Any,
    store: ToolRunStore,
    run_id: str,
    *,
    tool_name: str,
    key: str | None,
    result_ttl_seconds: int,
    liveness_ttl_seconds: int,
) -> None:
    """Renew the run's liveness key, record and index entries every ``liveness_ttl_seconds / 3`` — a constant cadence.

    So a live run (including a slow sync tool offloaded to a thread, which leaves the loop free to run this task)
    never looks ``lost`` and never loses its record, however long it goes.

    A transient failure of a single refresh is logged and the loop CONTINUES: one
    failed pass must never stop the refresher, or a still-``running`` run would
    lose liveness while alive and be wrongly reconciled to ``lost``.
    """
    cadence = liveness_ttl_seconds / 3
    while True:
        try:
            await store.refresh_liveness(
                r,
                run_id,
                tool_name=tool_name,
                key=key,
                result_ttl_seconds=result_ttl_seconds,
                liveness_ttl_seconds=liveness_ttl_seconds,
            )
        except Exception:
            # Loud, not silent: log and keep refreshing on the next cadence rather
            # than letting one failed pass permanently kill the refresher.
            logger.warning("tool-run %s liveness refresh failed; retrying next cadence", run_id, exc_info=True)
        await asyncio.sleep(cadence)


def _visit_terminal_fields(tool_name: str, outcome: VisitOutcome, resumed: list[str]) -> dict[str, str]:
    """The terminal record of a run whose visit returned: ``succeeded`` with its result, else ``parked``.

    Both carry their value with wrapped secrets masked to the placeholder (a background run has no
    live-caller door to reveal them to). A value holding a non-finite float, which JSON cannot carry,
    raises :class:`~tai42_skeleton.utils.finite_json.NonFiniteNumberError`. A tool that raises or answers
    a failed call's result gives no outcome: its run is ``failed``.
    """
    if outcome.kind in ("result", "none"):
        status, value = _SUCCEEDED, outcome.result
    else:
        status, value = _PARKED, tai42_app.interactions.run_answer(outcome).model_dump(mode="json")
    return {
        "status": status,
        "finished_at": _pkg._now().isoformat(),
        "result": finite_json(mask_secrets(value), f"the result of tool {tool_name!r}"),
        "resumed_interactions": json.dumps(resumed),
    }


def _outcome_json(tool_name: str, outcome: object) -> str:
    """The failed ``outcome`` of ``tool_name`` as JSON; raises where the outcome cannot be stored or read back."""
    # Asked first: its refusal names the place.
    offending_path = find_unencodable_place(outcome)
    if offending_path is not None:
        raise ToolResultEncodingError(tool_name, offending_path)
    return finite_json(outcome, f"the outcome of tool {tool_name!r}")


def _failed_terminal_fields(tool_name: str, outcome: object, resumed: list[str]) -> dict[str, str]:
    """The terminal record of a run that raised ``RunTerminalFailed`` carrying ``outcome``.

    ``status: failed``, the plain :data:`FAILED_TERMINAL_MESSAGE` under ``error`` and ``outcome`` stored
    whole as JSON. Anything that keeps the outcome from being stored records why under ``error`` and no
    ``outcome``: a lone UTF-16 surrogate or a nesting past the deepest answer the named
    ``ToolResultEncodingError`` text, a non-finite float the
    :class:`~tai42_skeleton.utils.finite_json.NonFiniteNumberError` text, any other raise its own text.
    """
    fields = {
        "status": _FAILED,
        "finished_at": _pkg._now().isoformat(),
        "resumed_interactions": json.dumps(resumed),
    }
    try:
        fields["outcome"] = _outcome_json(tool_name, outcome)
    except Exception as exc:
        fields["error"] = error_text(exc)
    else:
        fields["error"] = FAILED_TERMINAL_MESSAGE
    return fields


async def _write_terminal(r: Any, store: ToolRunStore, run_id: str, tool_name: str, fields: dict[str, str]) -> None:
    """Write the run's terminal record whole, whatever cancels the run meanwhile; the cancellation then goes on.

    The write is gated on the record still being ``running``, so it never overwrites a ``lost`` a reader
    already wrote (one-way lost). A write that fails is logged and raised: a cancelled supervisor's own
    end is silent.
    """

    async def write() -> None:
        try:
            persisted = await store.mark_terminal_if_running(
                r, run_id, fields, _pkg.tool_runs_settings().result_ttl_seconds
            )
        except Exception:
            logger.exception(
                "tool-run %s (%s) ended as %s but its terminal write failed", run_id, tool_name, fields["status"]
            )
            raise
        if not persisted:
            logger.warning(
                "tool-run %s (%s) ended as %s but the record was already reconciled to lost; "
                "terminal write skipped (one-way lost)",
                run_id,
                tool_name,
                fields["status"],
            )

    await finish_through_cancellation(write(), what=f"the terminal write of tool-run {run_id}")


def _required_submit_context(submit_context: StateContext | None) -> StateContext:
    """The submit door's context a background run deposits; a submit run with none is refused."""
    if submit_context is None:
        raise MissingDoorContextError("a background tool-run submit")
    return submit_context


async def _supervise(
    run_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    acting_context: _SupervisedRunContext,
    propagate_failure: bool = False,
    submit_context: StateContext | None = None,
    extras: Mapping[str, Any] | None = None,
) -> None:
    """Run ``tool_name`` and persist its terminal record, refreshing liveness while it runs.

    ``acting_context`` carries the facts the run acts under, captured by the spawning caller
    (see :class:`_SupervisedRunContext`) and rebound here rather than read from an ambient
    scope: the background-submit task is a fresh root that inherited none, and the inline
    ``run_recorded`` task re-binds the same values it already carries.

    ``propagate_failure`` governs a tool that raises or answers a failed call's result: the
    failure is recorded either way, but when set the ORIGINAL exception is re-raised AFTER the
    record is written, so an inline caller's own failure surfacing (the hooks fan-out's per-hook
    error log) still fires.
    The detached submit supervisor leaves it off — it is the top of its task, with no caller
    to propagate to, so a recorded failure is the whole outcome (a re-raise would only reach
    the done-callback's generic task-failure log).

    ``submit_context`` (set on the submit-door path) is deposited around the run, so the tool's
    async park indexes under the caller's named subject; the inline ``run_recorded`` path passes
    none, running under the fire door's own already-deposited context.
    """
    # The run reads its settings through the cached accessor at each use and keeps only what it
    # derives from them: it is a root task that can outlive the generation that admitted it, so a
    # settings instance bound here would hold that generation's configuration for the whole run.
    store = ToolRunStore(_pkg.tool_runs_settings().key_prefix)
    # Rebind the run-acting facts the spawning caller captured (the bound execution identity the
    # dispatch authorizes as, its secret-read capability, and the run attribution) for the whole
    # run: a background submit's task inherited none of them (fresh root), an inline fire re-binds
    # the same values it already carries. The capability follows the identity the run acts as.
    with acting_context.bind():
        async with _pkg.client_ctx(RedisClient, _pkg.tool_runs_settings().redis) as r:
            refresher = asyncio.create_task(
                _refresh_liveness_loop(
                    r,
                    store,
                    run_id,
                    tool_name=tool_name,
                    key=acting_key(),
                    result_ttl_seconds=_pkg.tool_runs_settings().result_ttl_seconds,
                    liveness_ttl_seconds=_pkg.tool_runs_settings().liveness_ttl_seconds,
                )
            )
            # Bind this run's id as the interaction origin for the tool body, so a
            # question the tool raises through ``ask`` is attributed to the run.
            origin_token = set_interaction_origin(run_id)
            # Detached: this run has no live caller holding a connection, so the turn budget
            # does not apply — covers a background submit AND a store-ON hook fire.
            detached_token = mark_detached_run()
            tool_error: Exception | None = None
            try:
                # Arm the resumed-interaction collector for the dispatch span: a submit/hook run
                # whose tool resumes or takes a parked entry records those interaction ids in its
                # terminal record. Every terminal path below writes ``list(resumed)`` as the
                # JSON-encoded ``resumed_interactions`` field (``[]`` when it resumed nothing).
                with collect_resumed_interactions() as resumed:
                    try:
                        if propagate_failure:
                            # Both inline callers reach this branch, and neither opens a second visit
                            # here: the hook/trigger fire runs INSIDE the hook door's OWN visit (that
                            # visit's start IS this run), and the crash-resume re-drive replays a
                            # lost background submit under the SAME state context that submit ran under,
                            # as its detached run, both deposited around this call by the reconciler. A
                            # visit here would nest a visit inside a visit — the already-deposited ambient
                            # context owns the run. Run the tool
                            # under that context and normalise the raw return the SAME way the visit
                            # does, so the record carries the one park-answer shape both direct doors
                            # return.
                            result = await tai42_app.tools.run_tool(
                                tool_name, arguments, offload_sync=True, extras=extras, raise_failed_result=True
                            )
                            outcome = await tai42_app.interactions.normalise_started(result)
                        else:
                            # The background-submit path starts through the shared visit under the
                            # submit door's context, so an async park of the run indexes under the
                            # named subject and the terminal record carries the same park answer the
                            # sync door returns.
                            with state_context(_required_submit_context(submit_context)):
                                outcome = await tai42_app.interactions.visit(
                                    target_name=tool_name,
                                    cancel=[],
                                    resume=[],
                                    start=lambda started_extras: _run_submitted(tool_name, arguments, started_extras),
                                    extras=extras or {},
                                    receives_outcome=False,
                                )
                        # ONE terminal-record shaping over the VisitOutcome. A ``result``/``none``
                        # terminal SUCCEEDED — its wrapped secrets masked to the placeholder before
                        # they land in the durable record (a background run has no live-caller door
                        # to reveal them to). An ``asks``/``parked`` terminal did NOT succeed: its
                        # answer is delivered out of band by the run's own resumer, so it terminates
                        # PARKED carrying the shared run answer (``kind`` ``asks`` or ``parked``) —
                        # the SAME shape a poller reads off the sync door, so a caller-ask park is
                        # answerable through ``resume_parked``. A failed call's result gives no
                        # outcome (the dispatch raised it): it is recorded as the run's failure below,
                        # as is a value JSON cannot carry, which raises here.
                        fields = _visit_terminal_fields(tool_name, outcome, resumed)
                    except asyncio.CancelledError as cancel:
                        # A drain (process shutdown OR an epoch retire) cancelled this run
                        # mid-flight. Record it as ``failed`` through the same one-way CAS the
                        # normal path uses (so a record already reconciled to ``lost`` is never
                        # overwritten), naming the ACTUAL cause the drain passed as the cancel
                        # message, then re-raise so the cancellation propagates to the drain
                        # handler.
                        reason = cancel.args[0] if cancel.args else _DEFAULT_CANCEL_REASON
                        fields = {
                            "status": _FAILED,
                            "finished_at": _pkg._now().isoformat(),
                            "error": reason,
                            "resumed_interactions": json.dumps(resumed),
                        }
                        await _write_terminal(r, store, run_id, tool_name, fields)
                        raise
                    except RunTerminalFailed as exc:
                        # A driver's FAILED terminal: the record is the requester's copy of the
                        # failure, so the outcome is stored WHOLE as data under ``outcome`` (no key
                        # read out of it) beside the plain message under ``error``, and the log keeps
                        # the capped detail — the delivery the sync run-tool door makes.
                        logger.exception(
                            "tool-run %s (%s) failed on a terminal: %s",
                            run_id,
                            tool_name,
                            failed_outcome_detail(exc.outcome),
                        )
                        tool_error = exc
                        fields = _failed_terminal_fields(tool_name, exc.outcome, resumed)
                    except Exception as exc:
                        # Persist the raised error as record data so the requester reads it; logged
                        # too, never dropped. An inline caller additionally re-raises it below.
                        logger.exception("tool-run %s (%s) failed", run_id, tool_name)
                        tool_error = exc
                        fields = {
                            "status": _FAILED,
                            "finished_at": _pkg._now().isoformat(),
                            "error": error_text(exc),
                            "resumed_interactions": json.dumps(resumed),
                        }
                    await _write_terminal(r, store, run_id, tool_name, fields)
                    # Terminal record written; only now let the failure propagate to an inline
                    # caller so its own surfacing runs on top of the recorded failure.
                    if tool_error is not None and propagate_failure:
                        raise tool_error
            finally:
                reset_detached_run(detached_token)
                reset_interaction_origin(origin_token)
                refresher.cancel()
                with suppress(asyncio.CancelledError):
                    await refresher


async def run_recorded(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    extras: Mapping[str, Any] | None = None,
    crash_resume_eligible: bool,
) -> None:
    """Execute ``tool_name`` under the CURRENTLY bound execution identity, writing the full run-record lifecycle.

    ``crash_resume_eligible`` is whether the record may carry the tool's crash-resume flag, so a
    read-path reconcile re-drives it when it is found lost. A caller that redelivers the run itself
    (a hook run, which replays its own start) passes ``False``, so the record is never re-driven;
    the read-path re-drive passes ``True``.

    ``extras`` is the door start ``extras`` mapping the fired run reads through ``app.tools.extras()``;
    a hook door threads its ``extras_expr`` result here. It is stored beside ``arguments`` on a
    crash-resume-declared record so a re-drive replays the run WITH its warm data, and passed on both
    ``run_tool`` call sites (the store-off inline run and the ``_supervise`` task); ``None`` binds an
    empty mapping, exactly as a run with no door extras.

    On a crash-resume-declared record the ambient :class:`StateContext` (``current_state_context()``,
    the fire's own subject) is stored alongside ``arguments``/``extras`` too, so the re-drive can
    replay the run under the SAME subject the fire ran under — a park then indexes where the
    original's would have and a caller ask can still be raised. A fire with no subject stores none.

    Writes the SAME running -> succeeded/failed lifecycle a background submit
    writes — so a hook- or trigger-dispatched fire is listable via ``GET /api/tool-runs``
    and gettable by run id exactly as a submitted run, attributed to and indexed under the
    fire's runs_as key.

    Store OFF (no tool-run Redis configured): the tool still runs, unrecorded — the same
    OFF semantics as the rest of the tool-run surface, no error and no warning.

    Reserves NO ``max_concurrent_runs`` slot and detaches no supervisor task: the run is
    awaited inline and its capacity is the CALLER's to bound (the hook-run runtime's
    per-process ``max_workers`` slots), never the submit door's per-worker slot pool. A failure
    creating the record propagates loudly to the caller.

    A drain that cancels the run's supervisor surfaces as :class:`ToolRunDrainedError` carrying
    the drain's reason; any other cancel re-raises the caught ``CancelledError``.
    """
    from . import reconcile

    if not tool_runs_store_configured():
        # Detached, store OFF: run unrecorded but still with no live caller, so the
        # turn budget is skipped here exactly as on the store-ON path. The tool is
        # thread-offloaded like every other execution site, so a synchronous tool never
        # blocks the event loop — the OFF branch only skips recording, not the offload.
        detached_token = mark_detached_run()
        try:
            await tai42_app.tools.run_tool(
                tool_name, arguments, offload_sync=True, extras=extras, raise_failed_result=True
            )
        finally:
            reset_detached_run(detached_token)
        return

    store = ToolRunStore(_pkg.tool_runs_settings().key_prefix)
    # The record's principal and key are the fire's own bound identity's, so the record is
    # attributed and per-identity indexed exactly as a submit's is.
    # Create the detached record through the ONE shared seam both detached-record doors call:
    # it reads the generic crash-resume flag off the tool's registration meta and stores the
    # re-drive inputs (arguments, door extras, and — for a crash-resume run — the fire's ambient
    # subject context) with no second copy of the field list. The fire's ambient context is the
    # subject the re-drive replays under; the store writes it only on a crash-resume record.
    async with _pkg.client_ctx(RedisClient, _pkg.tool_runs_settings().redis) as r:
        run_id = await reconcile.create_recorded_run(
            r,
            store,
            tool_name,
            principal=acting_principal(),
            key=acting_key(),
            arguments=arguments,
            extras=extras,
            state_context=current_state_context(),
            crash_resume_eligible=crash_resume_eligible,
        )
    # Run under a supervisor task ENROLLED in the drain registry exactly like a submitted
    # run — so a drain (process shutdown or an epoch retire) cancels-and-awaits it and its
    # terminal write lands BEFORE the pooled clients close, never leaving a completed run
    # stuck ``running`` to reconcile to ``lost``. The task reserves NO ``max_concurrent_runs``
    # slot (its capacity is the hook-run runtime's per-process ``max_workers`` slots), so its
    # done-callback only clears the registry, never the submit door's ``_ACTIVE_RUNS`` count.
    # The run is still awaited INLINE, so ``propagate_failure`` re-raises a tool failure to
    # the caller exactly as a direct await would.
    task = asyncio.create_task(
        _supervise(
            run_id,
            tool_name,
            arguments,
            extras=extras,
            propagate_failure=True,
            acting_context=_SupervisedRunContext.capture(),
        )
    )
    _enroll_supervisor(task)
    task.add_done_callback(_discard_supervisor)
    try:
        await task
    except asyncio.CancelledError as cancel:
        # A drain cancelled the enrolled run task directly: its terminal ``failed`` write
        # already landed and the task is done — surface the cancellation, typed as a drain
        # when the drain marked the task. If instead THIS awaiting context was cancelled (e.g.
        # the request drain severs the firing request) the run task is still live: propagate
        # the cancel so it writes its terminal record, then await it — never orphaning the
        # enrolled task nor double-cancelling a done one.
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            raise
        drained_reason = _DRAINED.get(task)
        if drained_reason is not None:
            raise ToolRunDrainedError(drained_reason) from cancel
        raise


def _in_flight(epoch: int | None, exclude: Collection[asyncio.Task[Any]]) -> list[asyncio.Task[None]]:
    """The unfinished enrolled supervisors ``epoch`` admitted (every one when ``None``), less ``exclude``."""
    return [
        t
        for t in _SUPERVISORS
        if not t.done() and t not in exclude and (epoch is None or _SUPERVISOR_EPOCH.get(t) == epoch)
    ]


async def wait_supervisors(*, epoch: int | None = None, exclude: Collection[asyncio.Task[Any]] = ()) -> None:
    """Wait, cancelling nothing, until every in-flight supervisor ``epoch`` admitted has ended.

    The wait before the cut: a graceful stop lets the runs it admitted finish and record their
    own result first, and :func:`drain_supervisors` cancels what is still running after it.
    With ``epoch`` ``None`` it waits for every run; ``exclude`` names supervisors not waited
    for. Repeats until a look finds none, so a run admitted while it waits is waited for too.
    No bound of its own: the caller's stop bounds it.
    """
    while tasks := _in_flight(epoch, exclude):
        await asyncio.wait(tasks)


async def drain_supervisors(
    deadline: float | None = None,
    *,
    epoch: int | None = None,
    reason: str = _DEFAULT_CANCEL_REASON,
    exclude: Collection[asyncio.Task[Any]] = (),
) -> None:
    """Cancel in-flight supervisors and wait, bounded, for each to write its terminal ``failed`` record.

    The cut after the wait: :func:`wait_supervisors` lets runs end on their own and cancels
    nothing; this cancels the runs still in flight. Each terminal record names ``reason``.
    Reused by two retire paths: process shutdown (:func:`_drain_supervisors`, all runs)
    and an epoch retire (a settings-profile apply swaps in a fresh serving surface and
    retires the old one). With ``epoch`` given, cancels ONLY the runs that generation
    admitted — a run admitted on the fresh epoch during the retire is left running;
    with ``epoch`` ``None`` it drains every run. Both cancel bounded by a budget so the
    retire always proceeds; a supervisor that misses the window is logged loudly and its
    run reconciles to ``lost`` later — an explicit, logged recovery, never a silent one.
    ``reason`` is passed as the cancel message so each cancelled run records the actual
    cause. ``deadline`` is a drain budget in SECONDS — a relative duration, not an
    absolute time (mirrors the kit's ``drain_epoch`` vocabulary); defaults to
    :func:`shutdown_drain_seconds`. ``exclude`` names supervisors left running: an epoch retire
    passes the runs that drive or wait on the reload gate, which includes the run driving
    that very retire.
    """
    tasks = _in_flight(epoch, exclude)
    if not tasks:
        return
    budget = deadline if deadline is not None else shutdown_drain_seconds()
    for t in tasks:
        _DRAINED[t] = reason
        t.cancel(reason)
    _done, pending = await asyncio.wait(tasks, timeout=budget)
    if pending:
        logger.error(
            "tool-runs retire: %d supervisor(s) did not finish their terminal write within "
            "the drain budget; those runs will reconcile to lost",
            len(pending),
        )


def shutdown_drain_seconds() -> float:
    """The bound of a healthy :func:`_drain_supervisors`: the supervisors' terminal-write wait."""
    return _pkg.tool_runs_settings().shutdown_drain_seconds


@tai42_app.lifecycle.on_shutdown
async def _drain_supervisors() -> None:
    """Cancel every in-flight supervisor at shutdown and drain them bounded by :func:`shutdown_drain_seconds`.

    Shutdown handlers run BEFORE ``_teardown_resources`` closes the pooled clients,
    so a cancelled supervisor still has a live Redis to write through.
    """
    await drain_supervisors(reason="the server is shutting down before the tool-run completed")
