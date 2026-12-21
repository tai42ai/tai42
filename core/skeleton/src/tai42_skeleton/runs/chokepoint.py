"""The run-lifecycle chokepoint that writes the runs-index row.

Entered by the dispatch scope around the OUTERMOST dispatch of any tool (a nested
dispatch is part of its outermost run, never its own row). It writes the START row at
dispatch entry — the run kind, the door, the principal and key the run acts as, the
preset where the dispatch is one's — and the terminal outcome, a failure's text and the
attempts at exit.

FAIL-SAFE BY CONSTRUCTION
-------------------------
Enumeration must never break a run. Every store touch is guarded: a store/DB error
at START logs and degrades to an unrecorded run (the dispatch proceeds); a terminal
write error logs and is swallowed. The ``current_trace_id()`` sample is a guard query
(returns ``None``, never raises). When the skeleton Postgres component is not
configured the chokepoint is a clean no-op — the runs index is simply OFF, like the
rest of the durable-store surface.

TRACE ID — the lineage the kit's run-trace opener gives
-------------------------------------------------------
``trace_id`` deep-links to the monitoring trace. The START write, the dispatch and the
terminal write run inside the kit's :func:`~tai42_kit.monitoring.open_run_trace`: a run
under an ambient lineage (a deferred call's span, a consumer's deposit) keeps it and opens
nothing; otherwise one ``run`` span opens, a child of the live span or the root of a new
trace, and its pair is deposited so a consumer the run calls nests under it. The row is
stamped with that lineage's trace. A backend that cannot record (noop/none) leaves
``trace_id`` NULL — the row is still fully enumerable by ``run_id`` and its identity,
only without a deep link. Whatever the START id, the terminal write backfills it only when
START missed it.

The ``run`` span records the dispatch arguments as its input and, when the run ends without
an escape, the observed result as its output (a run that raises keeps its input and records
the error, no output). A result the MCP edge observed after it revealed a secret is plaintext
there, so that output is recorded as the secret placeholder.

LIFECYCLE CORRELATION — the ``interaction_id`` column
-----------------------------------------------------
A dispatch that async-parks (returns a ``SuspendedInteraction``) terminates
``parked``, and its answer later fires a SEPARATE resume dispatch — a further row,
one per attempt to deliver that answer. The rows of that logical run are joined by the
park's interaction id, the one identifier both sides carry: the parked row records it from
the sentinel at the terminal write, and a resume row records it at START from the ambient
:func:`resume_origin` deposit the interactions continuation drive lays around its
``run_tool`` re-entry. First-set wins on the column (the store COALESCEs), so a
resume that parks AGAIN keeps its origin id and the new park's id is not separately
recorded — a single-park lifecycle joins fully; a multi-park chain is not end-to-end
walkable by this column alone. A dispatch that ends on a ``ResumeBuffered`` (a resume that
answered one ask and left its siblings open) also terminates ``parked``, but its open ids
are not a park this dispatch raised, so it writes no id: the row keeps its START value (the
resume origin of a continuation fire, else NULL); so does a ``ResumeHandedOff``, whose end is
another's to deliver. A resume dispatch a live drive turned away
(``DriveInProgressError`` under a resume origin) terminates ``parked`` the same way: its answer
is kept and the run's end arrives by another dispatch, so one park's id may join several rows.
No correlation available → NULL, never an error.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from tai42_contract.interactions import ResumeBuffered, ResumeHandedOff, SuspendedInteraction
from tai42_contract.monitoring import TokenUsage
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.tools import collect_dispatch_usage
from tai42_kit.db import component_store_configured
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.monitoring import RunTraceRoot, open_run_trace

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.runs.models import RunKind, RunOutcome
from tai42_skeleton.runs.nested_calls import collecting_nested_calls
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.tools.secret_reveal import secret_was_revealed
from tai42_skeleton.tools.turn_budget import spent_budget_error

logger = logging.getLogger(__name__)

# The ambient resume-origin deposit (the run-attribution / interaction-origin
# ContextVar discipline): the interactions continuation drive sets the parked
# interaction's id around the ``run_tool`` re-entry that resumes it, so the resume
# dispatch's START row can name the lifecycle it continues. ``None`` outside a
# continuation fire; a detached resume task carries the deposit on its context copy.
_resume_origin: ContextVar[str | None] = ContextVar("tai42_runs_resume_origin", default=None)


def get_resume_origin() -> str | None:
    """The interaction id whose resolution fired the current dispatch, or ``None`` outside a resume.

    A plain contextvar read, never raises.
    """
    return _resume_origin.get()


@contextmanager
def resume_origin(interaction_id: str) -> Iterator[None]:
    """Deposit ``interaction_id`` as the ambient resume origin for the wrapped dispatch.

    Resets in a ``finally`` (token discipline). Entered by the interactions continuation drive
    around its ``run_tool`` re-entry.
    """
    token = _resume_origin.set(interaction_id)
    try:
        yield
    finally:
        _resume_origin.reset(token)


# The ambient resume-lineage deposit, laid beside the resume origin: the chain keys of the
# chained calls the interaction the platform is currently driving is nested under (the
# ``chain_keys`` its park recorded), outermost first, then those its driver admits for one fire.
# Deposited only by the platform's own drives — a resume, a kill teardown, a give-up — and by the
# in-process driver that fires inside one, so the resume authorization reads nothing a caller
# passed. Empty outside a drive and for a park nested under no chained call.
_resume_lineage: ContextVar[tuple[str, ...]] = ContextVar("tai42_runs_resume_lineage", default=())


def get_resume_lineage() -> tuple[str, ...]:
    """The chain keys the interaction being driven is nested under, outermost first; empty outside a drive.

    A plain contextvar read, never raises.
    """
    return _resume_lineage.get()


@contextmanager
def resume_lineage(chain_keys: Sequence[str]) -> Iterator[None]:
    """Deposit ``chain_keys`` as the ambient resume lineage for the wrapped drive.

    Resets in a ``finally`` (token discipline). Entered beside :func:`resume_origin` by the
    platform's drives of a parked interaction, with the chain keys its park recorded.
    """
    token = _resume_lineage.set(tuple(chain_keys))
    try:
        yield
    finally:
        _resume_lineage.reset(token)


# The ambient delivery-fire deposit: the interactions delivery ladder sets the run's
# ``completion_id`` around the ONE ``run_tool`` that fires a door's out-of-band delivery-address
# tool, so that tool can assert it is being fired by the platform for the outcome it is about to
# deliver (``assert_delivery_authorized``). ``None`` outside a delivery fire; the value is the
# delivery id of the run whose terminal is being delivered.
_delivery_fire: ContextVar[str | None] = ContextVar("tai42_runs_delivery_fire", default=None)


def get_delivery_fire() -> str | None:
    """The ``completion_id`` of the delivery the platform is currently firing, or ``None``.

    A plain contextvar read, never raises.
    """
    return _delivery_fire.get()


@contextmanager
def delivery_fire(completion_id: str) -> Iterator[None]:
    """Deposit ``completion_id`` as the ambient delivery fire for the wrapped delivery-tool dispatch.

    The interactions delivery ladder wraps its single address-fire ``run_tool`` in this, so a door
    delivery-address tool it invokes passes ``assert_delivery_authorized(completion_id)``. Resets
    in a ``finally`` (token discipline).
    """
    token = _delivery_fire.set(completion_id)
    try:
        yield
    finally:
        _delivery_fire.reset(token)


# The ambient resumed-interaction collector: a run-lifecycle record (this chokepoint's
# outermost-run span, or the tool-runs supervisor's dispatch span) arms a fresh
# list for the span of the dispatch it records, and every visit that resumes or takes a
# parked entry under that span appends the interaction id it acted on through
# ``note_resumed_interaction``. An inline resume is a NESTED dispatch that opens no
# runs-index row of its own, so its lifecycle is recorded on the RESUMER's row — the
# collected list is written at that row's terminal write. ``None`` when no collector is
# armed: a door driving a visit with no record open records nothing (the designed
# no-record case, not an error). Contextvar discipline gives innermost-wins nesting — a
# record span nested inside another (a preset dispatched BY the supervisor) collects its
# own resumes onto its own row.
_resumed_collector: ContextVar[list[str] | None] = ContextVar("tai42_runs_resumed_collector", default=None)


def note_resumed_interaction(interaction_id: str) -> None:
    """Append ``interaction_id`` to the ambient resumed-interaction collector when one is armed.

    Called by the shared visit after it has resumed or taken a parked entry. With no
    collector armed (a door driving a visit outside any recorded run) nothing is recorded —
    the designed no-record case, never an error. A plain contextvar read plus list append.
    """
    collector = _resumed_collector.get()
    if collector is not None:
        collector.append(interaction_id)


@contextmanager
def collect_resumed_interactions() -> Iterator[list[str]]:
    """Arm a fresh resumed-interaction collector for the wrapped dispatch span.

    Yields the list the record writes at its terminal write; resets the contextvar in a
    ``finally`` (token discipline). A record span nested inside another arms its own list,
    so each record collects the resumes of its own span (innermost wins).
    """
    collector: list[str] = []
    token = _resumed_collector.set(collector)
    try:
        yield collector
    finally:
        _resumed_collector.reset(token)


def _summed[N: (int, float)](figures: Sequence[N | None]) -> N | None:
    """The sum of the figures given, or ``None`` when none was."""
    given = [figure for figure in figures if figure is not None]
    return sum(given[1:], given[0]) if given else None


def summed_usage(reports: Sequence[TokenUsage]) -> TokenUsage:
    """The usage ``reports`` add up to, each figure the sum of the reports that gave it, ``None`` where none did.

    A cost sum that overflows is left out, and logged: the usage holds without it.
    """
    cost_usd = _summed([report.cost_usd for report in reports])
    if cost_usd is not None and not math.isfinite(cost_usd):
        logger.warning("the cost of %d usage reports overflows; it is left out of their usage", len(reports))
        cost_usd = None
    return TokenUsage(
        input_tokens=_summed([report.input_tokens for report in reports]),
        output_tokens=_summed([report.output_tokens for report in reports]),
        total_tokens=_summed([report.total_tokens for report in reports]),
        cost_usd=cost_usd,
    )


def _safe_trace_id() -> str | None:
    """The active monitoring trace id, or ``None`` — a guard query that never raises.

    Imported lazily: monitoring reaches back across the app and the writer's
    ``current_trace_id`` is contractually a returns-``None``-never-raises guard, so a
    missing/failed backend simply yields no deep link.
    """
    try:
        from tai42_skeleton.monitoring import get_monitoring

        return get_monitoring().writer.current_trace_id()
    except Exception:
        logger.debug("runs-index: current_trace_id sample failed", exc_info=True)
        return None


class RunRecord:
    """A live run row's handle.

    The binding calls :meth:`observe` with the dispatch result so a park signal (any of the
    contract's) is recorded as ``parked``, never ``success``. A ``SuspendedInteraction``
    carries its ``interaction_id`` as the row's lifecycle-correlation key; a ``ResumeBuffered``
    (a resume that left sibling asks open) carries none, so the row keeps the START's resume
    origin, and so does a ``ResumeHandedOff``. A dispatch that raises never reaches ``observe`` — the chokepoint records
    ``aborted`` (a cancellation), ``parked`` (a resume a live drive turned away) or ``error`` (any
    other escape) from the exception path.
    """

    def __init__(self, run_id: str | None = None) -> None:
        """Start unrecorded, with a ``success`` outcome, no interaction id, no attempts and no observed output.

        ``run_id`` is the row's id, ``None`` where the store is off and no row is written.
        """
        self.run_id = run_id
        self.recorded = False
        self.outcome: RunOutcome = "success"
        self.interaction_id: str | None = None
        self.observed = False
        self.output: object = None
        self.attempts: list[dict[str, Any]] = []
        self.connections: list[dict[str, Any]] = []

    def note_attempt(self, attempt: dict[str, Any]) -> None:
        """Record one attempt's outcome, in order."""
        self.attempts.append(attempt)

    def note_connection(self, connection: dict[str, Any]) -> None:
        """Record a connection the run used — its ``connection_id`` and whether it is ``shared`` — once, in order."""
        if connection not in self.connections:
            self.connections.append(connection)

    def observe(self, result: object) -> None:
        """Record the outcome from a dispatch ``result``: ``parked`` on a park signal, else ``success``.

        ``result`` is the run's output.
        """
        self.observed = True
        self.output = result
        if isinstance(result, SuspendedInteraction):
            self.outcome = "parked"
            self.interaction_id = result.interaction_id
        elif isinstance(result, ResumeBuffered | ResumeHandedOff):
            self.outcome = "parked"
            self.interaction_id = None
        else:
            self.outcome = "success"
            self.interaction_id = None

    def observe_park(self, interaction_id: str, *, output: object) -> None:
        """Record a park recognized from a SERIALIZED dispatch result, by its interaction id.

        Used at the MCP wire marker, where the sentinel type is not available; ``output`` is the
        serialized result that carried the marker, the run's output.
        """
        self.observed = True
        self.output = output
        self.outcome = "parked"
        self.interaction_id = interaction_id


def _record_run_output(root: RunTraceRoot, record: RunRecord) -> None:
    """Record ``record``'s observed output on ``root``: the placeholder when the MCP edge revealed a secret in it."""
    if record.observed:
        root.record_output(SECRET_PLACEHOLDER if secret_was_revealed() else record.output)


@asynccontextmanager
async def record_outermost_run(
    *,
    kind: RunKind,
    door: str,
    principal: str | None,
    key: str | None,
    tool: str,
    preset: tuple[str, int] | None,
    arguments: Mapping[str, Any] | None,
) -> AsyncIterator[RunRecord]:
    """Write one runs-index row around an outermost dispatch.

    ``kind`` is the run kind, ``door`` the door the dispatch entered through, ``principal`` and
    ``key`` the account and minted key it acts as, ``tool`` the name it dispatched, ``preset`` the
    registered preset's name and
    active version where the dispatch is one's, and ``arguments`` the input of the run's ``run``
    span (``None`` records none).

    On enter: mint a ``run_id``, read the ambient resume origin (the parked interaction id when
    this dispatch is a continuation fire, else NULL), sample the trace id, and INSERT the
    ``running`` START row. On exit: UPDATE the terminal outcome — ``aborted`` if a cancellation
    escaped the block, ``parked`` with no error if a live drive turned this resume dispatch away
    (``DriveInProgressError`` under a resume origin), ``error`` if anything else raised, else the
    observed outcome (``success`` / ``parked``, a suspended park carrying its interaction id) —
    with the text of the error an ``error`` run's caller gets, ``ended_at``, a backfilled trace id,
    the attempts, the nested calls, the interaction ids this run resumed or took and the usage
    reported through the contract's dispatch-usage seam, summed. The handle carries the row's id.
    A no-op (still yields a handle, its ``run_id`` ``None``) when the store is OFF; a failed START
    write keeps the id and writes nothing terminal.

    RESUMED-INTERACTION ROLL-UP — every visit under this run's span, nested dispatches included,
    appends its resumed/taken interaction ids to the ONE collector armed here, because a nested
    dispatch opens no runs-index row of its own; the row records the whole span's list at its
    terminal write. Usage rolls up the same way: every report under the span reaches the one collector
    armed here as it is made, a nested dispatch's and one of a task that outlives that dispatch among
    them. So do the nested calls: the entry of each, at every depth, is added to the one list armed here
    as the call ends, and written once.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        yield RunRecord()
        return

    store = get_run_index_store()
    run_id = secrets.token_urlsafe(16)
    record = RunRecord(run_id)
    preset_name, preset_version = preset if preset is not None else (None, None)
    started = datetime.now(UTC)
    origin = get_resume_origin()

    # Enter the run's lineage BEFORE the START write, so the row is stamped with the trace
    # it deep-links to and the dispatch runs inside it. The opener is fail-safe for a run
    # with no config, so this can never break a run.
    with open_run_trace(input_=arguments) as root:
        lineage = root.context
        start_trace_id = lineage.trace_id if lineage is not None else None
        started_ok = False
        try:
            await store.insert_start(
                run_id,
                kind=kind,
                door=door,
                principal=principal,
                key=key,
                tool_name=tool,
                preset_name=preset_name,
                preset_version=preset_version,
                trace_id=start_trace_id,
                interaction_id=origin,
                started_at=started.isoformat(),
            )
            started_ok = True
        except Exception:
            # Enumeration must never break a run: a failed START write degrades to an
            # unrecorded run, logged loudly, and the dispatch proceeds untouched.
            logger.warning(
                "runs-index: failed to record the start of run %s through door %r; run left unrecorded",
                run_id,
                door,
                exc_info=True,
            )

        if not started_ok:
            # Yield OUTSIDE the ``except`` above: a ``yield`` inside a handler would leave
            # the swallowed START error active, so any exception the dispatch raises would
            # be chained onto it as ``__context__`` — corrupting the run's error (and its
            # secret-redaction invariants). Recording nothing terminal for an unrecorded run.
            yield record
            _record_run_output(root, record)
            return

        record.recorded = True
        escape_outcome: RunOutcome | None = None
        failure: BaseException | None = None
        # Arm the resumed-interaction collector for the dispatch span: every visit that
        # resumes or takes a parked entry under this run — nested dispatches
        # included, since they open no row of their own — appends to this list, written at
        # the terminal below. The contextvar token resets when the ``with`` block exits.
        with (
            collect_resumed_interactions() as resumed,
            collect_dispatch_usage() as usage,
            collecting_nested_calls() as calls,
        ):
            try:
                yield record
            except BaseException as exc:
                # A cancellation (user abort, shutdown drain, epoch retire) is a distinct
                # terminal ``aborted`` — cancelled is not failed — and MUST propagate
                # immediately: recorded in the ``finally`` below, never swallowed here. The turn
                # budget's own cancellation is the run's failure, its caller answered with an error, as
                # any other escape (tool failure, SystemExit) is. The failure is the one the caller gets.
                failure = spent_budget_error(exc)
                if failure is None and not isinstance(exc, asyncio.CancelledError):
                    failure = exc
                if origin is not None and isinstance(failure, DriveInProgressError):
                    # A resume a live drive turned away ended nothing: the run's end is another dispatch's.
                    escape_outcome, failure = "parked", None
                else:
                    escape_outcome = "aborted" if failure is None else "error"
                raise
            else:
                _record_run_output(root, record)
            finally:
                outcome: RunOutcome = escape_outcome if escape_outcome is not None else record.outcome
                ended = datetime.now(UTC)
                error = None if failure is None else error_text(failure)
                # Backfill the trace id only when START missed it — a body that opened its trace
                # after START may make it sampleable now.
                end_trace_id = None if start_trace_id is not None else _safe_trace_id()
                try:
                    # On the ``aborted`` path this write runs while the CancelledError is
                    # propagating — a best-effort UNSHIELDED attempt, the tool-run drain
                    # idiom (a drain cancels each task exactly once, then waits, so the
                    # await normally completes). Deliberately no shield: recording must
                    # never block a cancellation. If a second cancellation lands mid-write,
                    # the ``except Exception`` below does not catch it, the CancelledError
                    # propagates, and the row honestly stays ``running`` (the same
                    # crash-interrupted posture an abrupt process death leaves).
                    await store.update_outcome(
                        run_id,
                        outcome,
                        ended.isoformat(),
                        error=error,
                        trace_id=end_trace_id,
                        interaction_id=record.interaction_id,
                        resumed_interactions=list(resumed),
                        attempts=list(record.attempts),
                        connections=list(record.connections),
                        calls=list(calls),
                        usage=summed_usage(usage),
                    )
                except Exception:
                    logger.warning(
                        "runs-index: failed to record terminal outcome %r for run %s", outcome, run_id, exc_info=True
                    )
