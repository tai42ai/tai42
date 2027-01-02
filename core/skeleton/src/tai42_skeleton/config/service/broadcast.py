"""The persist tail: broadcast the reload to the whole fleet, and settle its recycle.

Guarantees every post-persist failure surfaces as a fleet-report-carrying error rather
than a raw exception.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from typing import TYPE_CHECKING, cast

from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.app.bus.models import FleetResult, LocalApplyResult, WorkerIdentity, WorkerKind
from tai42_skeleton.app.bus.ops import ReloadConfig
from tai42_skeleton.app.bus.worker_bus import WorkerBus
from tai42_skeleton.app.discarded_build import discarded_build_statement
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.writer_exit import require_writer_exit_held
from tai42_skeleton.config.recycle_policy import with_own_statement
from tai42_skeleton.config.recycle_roll import (
    RollFailedError,
    RollOutcome,
    decide_and_roll,
    pinned_recycle_targets,
)
from tai42_skeleton.config.roll_handoff import RollHandOffUnknownError
from tai42_skeleton.config.service.base import _ConfigServiceBase
from tai42_skeleton.config.service.deferred_roll import (
    DeferredReload,
    DeferredRolls,
    active_deferral,
)
from tai42_skeleton.config.service.results import (
    FleetReloadOutcome,
    PersistedChange,
)
from tai42_skeleton.operations._broadcast import (
    FleetBroadcastError,
    apply_and_publish,
    log_non_convergence,
    op_start_census,
    validate_fleet_targets,
)

if TYPE_CHECKING:
    from tai42_skeleton.app.recycle import RecycleReport

logger = logging.getLogger(__name__)


def _decision_report(report: FleetResult, writer: WorkerIdentity, local: LocalApplyResult | None) -> FleetResult:
    """The report the recycle decision reads: ``report``, with the writer's own statement kept.

    A broadcast that could not reach the bus leaves a report with no worker rows, the writer's
    own among them. The writer still knows what its own reload ``local`` answered, so when that
    entry answers for its env — an applied reload, or one refused at its epoch build
    (:func:`~tai42_skeleton.config.recycle_policy.answers_for_env`) — its row joins the report the
    decision reads, and the writer is judged from it as in a report the bus completed
    (:func:`~tai42_skeleton.config.recycle_policy.with_own_statement`). Any other failed entry,
    or none, leaves the report as it is, the writer's state unknown. ``report`` itself, which
    the reply carries, is never changed.
    """
    if report.reachable or local is None:
        return report
    return with_own_statement(report, local.as_row(writer.name))


class _BroadcastMixin(_ConfigServiceBase):
    """Post-persist fleet-broadcast tail shared by every pipeline, and the fleet soft restart.

    The tail also settles the fleet recycle, in one place for every pipeline: the census read
    once before this process's build pins the recycle targets (:meth:`_census_at_start`), and once the
    reload's report is in, :meth:`_settle_recycle` decides from it which workers need a restart
    (:func:`~tai42_skeleton.config.recycle_policy.recycle_decision`) and rolls the recycle over
    them. Inside a :func:`~tai42_skeleton.config.service.deferred_roll.deferring_rolls` scope the
    reload is recorded instead, and :meth:`run_deferred_rolls` decides and rolls once over the
    scope.
    """

    _orchestrate: Callable[..., Awaitable[RecycleReport]]

    async def _census_at_start(
        self, writer: WorkerIdentity, op_name: str, *, targets: list[str] | None
    ) -> tuple[dict[str, int] | None, dict[str, tuple[WorkerKind, int]]]:
        """Read the census once BEFORE the local apply: the reload's expected membership and the recycle pin.

        A reimporting reload is slow enough for a sibling's presence to fade across it, and the
        publish census would then never expect a worker that was live when the op began, nor would
        the roll target it. One read yields both facts: the ``{name: generation}`` membership the
        publish is judged against, and every census row of a recycle target kind but the writer
        (``name -> (kind, generation)``, gap rows included: the roll waits a target that is not
        ready back to ready before recycling it). A reload naming its ``targets`` is judged
        against its target list, and the membership gives each named target's life: a newer life
        that holds the target's slot and has not joined reads ``departed``.

        A census that cannot be read yields ``(None, {})`` (:func:`op_start_census`): no recycle
        target is pinned; the publish-time census stands in for a whole-fleet reload's membership,
        and a named target that census does not see is expected at the last life its slot minted.
        The failed read never aborts the change.
        """
        bus = cast("WorkerBus", self._bus)
        without = (
            "a named target off the publish-time census is expected at the last life its slot minted and no recycle "
            "target is pinned"
        )
        if targets is None:
            without = (
                "the publish-time census stands in for the membership (a worker whose presence fades during the "
                "local apply may go unreported) and no recycle target is pinned"
            )
        rows = await op_start_census(bus.census, op_name, without=without)
        if rows is None:
            return None, {}
        return bus.expected_from_census(rows), pinned_recycle_targets(rows, writer.name)

    def _record_reload(
        self, writer: WorkerIdentity, pinned: Mapping[str, tuple[WorkerKind, int]], report: FleetResult
    ) -> bool:
        """Record the reload in the active ``deferring_rolls`` scope; ``False`` outside one."""
        deferral = active_deferral()
        if deferral is None:
            return False
        deferral.reloads.append(DeferredReload(writer=writer, pinned=dict(pinned), report=report))
        return True

    async def _settle_recycle(
        self,
        report: FleetResult,
        writer: WorkerIdentity,
        pinned: Mapping[str, tuple[WorkerKind, int]],
        *,
        local: LocalApplyResult | None,
        change: str,
        span_release_error: str | None,
    ) -> RollOutcome | None:
        """Settle the fleet recycle a persisted change's reload owes: the roll's outcome, ``None`` when it is deferred.

        The decision reads ``report`` with the writer's own entry ``local`` kept when the
        broadcast could not reach the bus (:func:`_decision_report`). Inside a ``deferring_rolls``
        scope that report is recorded there and nothing is decided (``None``). Otherwise the
        decision is read from it and the roll run (:meth:`_decide_and_roll`), the writer's own
        restart, when it needs one, left to its post-reply self-exit, armed only on a converged
        roll.
        A roll that fails — a roll a bounded run could not hand to its member among them
        (:class:`~tai42_skeleton.config.recycle_roll.RollFailedError`) — runs after the persist,
        so it surfaces as a :class:`FleetBroadcastError` carrying ``report`` with the roll's
        failure named on its error (:func:`_noting_roll_failure`) and the outcome the failed roll
        leaves as its :attr:`~FleetBroadcastError.roll`, as do the write exclusion's failed
        releases ``span_release_error``, which the error carries too.
        """
        decided = _decision_report(report, writer, local)
        if self._record_reload(writer, pinned, decided):
            return None
        try:
            return await self._decide_and_roll(decided, writer, pinned, change=change)
        except RollFailedError as failed:
            report = report.model_copy(update={"error": _noting_span_release(report.error, span_release_error)})
            error = FleetBroadcastError(
                report.op,
                _noting_roll_failure(report, failed.failure, change=change),
                failed.failure,
                span_release_error=span_release_error,
                local=local,
            )
            error.roll = failed.outcome
            raise error from failed.failure

    async def _settle_failed_recycle(
        self,
        error: FleetBroadcastError,
        writer: WorkerIdentity,
        pinned: Mapping[str, tuple[WorkerKind, int]],
        *,
        change: str,
    ) -> FleetBroadcastError:
        """Settle the fleet recycle a reload whose propagation failed still owes, and return ``error`` to raise.

        The decision reads ``error``'s report as it reads a successful one, with the writer's own
        entry kept when the broadcast could not reach the bus and that entry answers for its env
        (:func:`_decision_report`). A worker whose own reload was refused at its epoch build — the
        build discarded before its swap, its row stating so with the recycle-class drift standing
        after the discard (:func:`~tai42_skeleton.app.discarded_build.discarded_build_statement`) —
        serves its previous epoch under the env the discard restored: its state is known, and a
        restart it owes for that drift is withheld, since the stored config did not build on it. A
        worker whose own reload failed any other way, a worker with no row, a sibling of an
        unreachable report — each is a state unknown: a sibling is asked once it is ready and
        restarted unless it confirms clean or its reply states a refused build (its restart then
        withheld), and the writer, which cannot be asked at its own roll, needs its own restart,
        left to its post-reply self-exit and armed only on a converged roll. Either way
        ``error`` is raised. Inside a ``deferring_rolls`` scope the report is recorded for the
        scope's decision and ``error`` carries no roll; otherwise the roll runs and rides ``error``
        (:meth:`_rolled_onto`).
        """
        if self._record_reload(writer, pinned, _decision_report(error.report, writer, error.local)):
            return error
        return await self._rolled_onto(error, writer, pinned, change=change)

    async def _rolled_onto(
        self,
        error: FleetBroadcastError,
        writer: WorkerIdentity,
        pinned: Mapping[str, tuple[WorkerKind, int]],
        *,
        change: str,
        addressed: Set[str] | None = None,
    ) -> FleetBroadcastError:
        """Run the roll ``error``'s report owes and ride it on ``error``, returned to raise.

        The decision reads the report :func:`_decision_report` gives for ``error``. The roll
        (:meth:`_decide_and_roll`) rides ``error`` as its
        :attr:`~FleetBroadcastError.roll`. A roll that armed the writer's own exit
        (``self_exit_armed``) owed it into the edge's writer-exit scope, which runs it after the error
        reply. The roll is read as roll fields by the unbounded HTTP error handler's body
        (:func:`~tai42_skeleton.app.error_envelope.fleet_broadcast_error_handler`) and a backup
        import's section report; a run-tool call, an MCP tool call and a job answer with the
        raised failure's text alone. A roll that itself fails
        (:class:`~tai42_skeleton.config.recycle_roll.RollFailedError`) never hides the failure
        ``error`` raises: the roll's failure is logged at ERROR and named on ``error``'s report
        error, the outcome it leaves rides ``error`` as its roll, and ``error`` is still the one
        raised.
        """
        try:
            error.roll = await self._decide_and_roll(
                _decision_report(error.report, writer, error.local), writer, pinned, change=change, addressed=addressed
            )
        except RollFailedError as failed:
            error.roll = failed.outcome
            error.report = _noting_roll_failure(error.report, failed.failure, change=change)
        return error

    async def _decide_and_roll(
        self,
        report: FleetResult,
        writer: WorkerIdentity,
        pinned: Mapping[str, tuple[WorkerKind, int]],
        *,
        change: str,
        writer_exits: bool = True,
        addressed: Set[str] | None = None,
        holds: Sequence[str] = (),
    ) -> RollOutcome:
        """Decide from ``report`` which workers need a restart and roll over them with this pipeline's orchestrator.

        The one decide-and-roll path every reload settles through
        (:func:`~tai42_skeleton.config.recycle_roll.decide_and_roll`); ``holds`` names the roll
        holds the member carrying a handed-off roll keeps.
        """
        return await decide_and_roll(
            cast("WorkerBus", self._bus),
            report,
            writer,
            pinned,
            change=change,
            orchestrate=self._orchestrate,
            writer_exits=writer_exits,
            addressed=addressed,
            holds=holds,
        )

    async def _broadcast_reload(
        self, persisted: PersistedChange, *, change: str
    ) -> tuple[FleetResult, RollOutcome | None]:
        """Broadcast the reload of ``persisted`` to the whole fleet, and settle its recycle.

        Returns the fleet report and the roll's outcome, ``None`` inside a
        :func:`~tai42_skeleton.config.service.deferred_roll.deferring_rolls` scope, where the reload
        is recorded and the scope's decision judges once (:meth:`run_deferred_rolls`). This process
        built the change before it persisted, so nothing reloads here: its own entry is the build's
        (:class:`~tai42_skeleton.config.service.results.BuiltGeneration`). A process that swapped
        nothing publishes with no self entry; the member it acts for converges as a sibling and is
        the writer the decision judges from its row. ``change`` names the change in the logs.

        Post-persist contract: this runs only after the persist has committed, and EVERY failure
        surfaces as a :class:`FleetBroadcastError` carrying a fleet report, so a caller keys on one
        shape: it means the change LANDED but its propagation failed, while a bare raise of a write
        means nothing persisted. A reload of this process that failed once the write was stored
        (``built.failure``) publishes a ``failed`` self entry, so the siblings converge on the stored
        config, and is then re-raised as one with the report. A broadcast that raises anything other than the
        transport-unreachable shape the bus already folds into a returned report (e.g. a redis
        ``ResponseError``, or a malformed presence key the census cannot parse) is re-raised as one
        carrying the honest bus-unreachable report (no worker list, only the error); the recycle
        still settles on it (:meth:`_settle_failed_recycle`). The write exclusion's failed releases
        ride the raised error and are named in its report's error. An unconfirmed worker is a loud
        ERROR log and an explicit report entry, and the call returns.
        """
        built, release_error = persisted.built, persisted.span_release_error
        start = built.start
        if start is None:
            raise RuntimeError("a host-side process has no place on the worker bus to broadcast a write from")
        try:
            report = await self._bus.publish(
                ReloadConfig(op="reload_config"), None, built.local, expected_at_start=start.expected_at_start
            )
        except Exception as broadcast_error:
            error = named_error_text(broadcast_error)
            if built.failure is not None:
                error = f"{error} (local reload also failed: {named_error_text(built.failure)})"
            error = _noting_span_release(error, release_error)
            report = FleetResult(op="reload_config", reachable=False, error=error)
            raise await self._settle_failed_recycle(
                FleetBroadcastError(
                    "reload_config", report, broadcast_error, span_release_error=release_error, local=built.local
                ),
                start.writer,
                start.pinned,
                change=change,
            ) from broadcast_error
        log_non_convergence(report)
        if built.failure is not None:
            if release_error is not None:
                report = report.model_copy(update={"error": _noting_span_release(report.error, release_error)})
            raise await self._settle_failed_recycle(
                FleetBroadcastError(
                    report.op, report, built.failure, span_release_error=release_error, local=built.local
                ),
                start.writer,
                start.pinned,
                change=change,
            ) from built.failure
        roll = await self._settle_recycle(
            report, start.writer, start.pinned, local=built.local, change=change, span_release_error=release_error
        )
        return report, roll

    async def run_deferred_rolls(
        self, deferral: DeferredRolls, *, change: str, writer_exits: bool = True, holds: Sequence[str] = ()
    ) -> RollOutcome | None:
        """Decide and roll once over the reloads a ``deferring_rolls`` scope recorded.

        ``None`` when no run in the scope recorded a reload. Otherwise the decision reads the report
        the scope's latest run recorded (:class:`DeferredReload`) over every target the runs pinned
        (:meth:`DeferredRolls.merged`), and the roll and the verdict follow as for an inline run
        (:meth:`_decide_and_roll`): a scope whose latest run raised before its broadcast answered
        recorded a report with no sibling rows — the writer's own entry kept in it when that entry
        answers for its env (:func:`_decision_report`) — so every pinned sibling is unknown, asked
        once it is ready and restarted unless it confirms clean or its reply states a refused build
        (its restart then withheld). ``writer_exits`` says whether the writer's own restart can
        follow as its post-reply self-exit (an error reply arms it too); a caller whose reply cannot
        carry it passes ``False``, so the roll defers no self recycle and a writer still bound to a
        moved key is listed in the verdict. ``holds`` names what the caller holds across the roll as
        roll holds (:mod:`~tai42_skeleton.config.roll_holds`), which the member a handed-off roll
        goes to keeps until that roll ended. A roll that stops is logged at ERROR naming ``change``
        and returned as the partial report, as an inline roll is.
        """
        reload = deferral.merged()
        if reload is None:
            return None
        return await self._decide_and_roll(
            reload.report, reload.writer, reload.pinned, writer_exits=writer_exits, change=change, holds=holds
        )

    async def reload_fleet(self, targets: list[str] | None, *, change: str) -> FleetReloadOutcome:
        """Soft-restart the fleet from persisted config (all workers, or only ``targets``), then settle its recycle.

        ``targets`` are checked against the census before anything reloads (a name absent from it is
        a :class:`~tai42_skeleton.operations.errors.BadRequestError`). The one census read before
        the local reload pins the recycle targets and gives the membership the report is judged
        against, each named target's life in it. This worker reloads through the gate when it is a member the
        reload addresses (:func:`apply_and_publish`). A local reload that fails still broadcasts —
        the siblings converge on the persisted state — and the recycle below still settles on its
        report: a writer's reload refused at its epoch build leaves it serving its previous epoch
        under the env the discard restored, its state known and a restart it owes for the drift
        standing after the discard withheld, and any other failed reload of the writer is a state
        unknown; then :class:`FleetBroadcastError` is raised with the fleet report and that roll
        attached (:meth:`_rolled_onto`), the roll's own failure, when it fails, named on that
        report.

        Once the report is in, the workers the reload addressed that report a recycle-class key off
        its bound value are restarted one at a time, and the siblings whose state is unknown are
        asked once ready and restarted unless their reply confirms them clean or states a refused
        build (their restart then withheld); the writer is never asked, and when its own state is
        unknown it needs its own restart; a worker whose reload was refused at its epoch build yet
        reports keys is left running, its restart withheld and named in the verdict
        (:meth:`_decide_and_roll`; ``change`` names it in the logs); the writer's own restart, when
        it was addressed and needs one, is left to its post-reply self-exit, armed only on a
        converged roll. A broadcast that
        could not reach the bus leaves a report with no row for the writer: its own entry, applied
        or refused at its epoch build, still answers for its env and is judged as such
        (:func:`_decision_report`).
        """
        bus = cast("WorkerBus", self._bus)
        # The soft restart is this worker's own change: the edge that admitted it holds its exit
        # until it answers, so a recycle op from another worker's roll never ends it mid-reload.
        require_writer_exit_held(bus, change)
        await validate_fleet_targets(bus, targets)
        writer = bus.member_identity
        at_start, pinned = await self._census_at_start(writer, "reload_config", targets=targets)
        addressed = None if targets is None else set(targets)
        try:
            report, local = await apply_and_publish(
                bus,
                ReloadConfig(op="reload_config"),
                targets,
                lambda: reload_gate.run(self._admin.reload_config, reimports=True),
                expected_at_start=at_start,
                publish_on_local_failure=(Exception,),
                failure_payload=discarded_build_statement,
            )
        except FleetBroadcastError as error:
            await self._rolled_onto(error, writer, pinned, change=change, addressed=addressed)
            raise
        roll = await self._decide_and_roll(
            _decision_report(report, writer, local), writer, pinned, change=change, addressed=addressed
        )
        return FleetReloadOutcome(fleet=report, roll=roll)


def _noting_span_release(error: str | None, span_release_error: str | None) -> str | None:
    """A fleet report's ``error`` with the write exclusion's failed releases appended, each by name, if any."""
    if span_release_error is None:
        return error
    note = f"also failed to release after the write persisted: {span_release_error}"
    return note if error is None else f"{error} ({note})"


def _noting_roll_failure(report: FleetResult, roll_error: Exception, *, change: str) -> FleetResult:
    """``report`` with the failure of the recycle roll its change owes named on its ``error``, logged at ERROR.

    The roll runs after the persist, so its failure rides the landed change's report and never
    replaces it. A roll that may have been sent to its member, whose answer is not known
    (:class:`~tai42_skeleton.config.roll_handoff.RollHandOffUnknownError`), is not judged failed:
    the note says it may have been sent and its answer is not known. A roll refused or raised is
    named failed.
    """
    failed = report.error
    cause = named_error_text(roll_error)
    if isinstance(roll_error, RollHandOffUnknownError):
        state = also_state = "may have been sent to its member, and its answer is not known"
    else:
        state, also_state = "failed", "also failed"
    note = (
        f"the recycle roll the change owes {state}: {cause}"
        if failed is None
        else f"{failed} (the recycle roll the change owes {also_state}: {cause})"
    )
    logger.error("%s: %s", change, note, exc_info=roll_error)
    return report.model_copy(update={"error": note})
