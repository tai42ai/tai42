"""The shared tool-dispatch lifecycle the ``run_tool`` seam enters around every dispatch.

Every door's tool call reaches the one ``ToolBinding.run_tool`` seam, which arms this lifecycle
around the dispatch — at the outermost dispatch the door admission and the runs-index row, and
around every dispatch the ambient invoked-tool deposit, the run-attribution stamp, the turn
budget, a registered preset's version stamp and the door/preset state binding.

The scope knows ONLY the tool name, its declared run kind and, for a registered preset, its
active version; it never inspects what a preset wraps — the platform stays agnostic to preset
contents.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from tai42_contract.interactions import RunEnd
from tai42_contract.tools import (
    ToolInvocation,
    current_tool_invocation,
    get_run_delivery_id,
    reset_current_tool_invocation,
    set_current_tool_invocation,
    tool_call_frame,
)

from tai42_skeleton.access_control.user import acting_key, acting_principal
from tai42_skeleton.runs.chokepoint import RunRecord, record_outermost_run
from tai42_skeleton.runs.connections_used import connection_used_record, noting_connections
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox.drain import run_entry_drain
from tai42_skeleton.tools.attribution import stamp_preset_attribution, stamp_run_attribution
from tai42_skeleton.tools.door_run import DoorRun, door_run, outermost_run
from tai42_skeleton.tools.run_admission import AdmittedRun, admit_outermost_dispatch
from tai42_skeleton.tools.state_binding import merge_bindings
from tai42_skeleton.tools.turn_budget import turn_budget

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tai42_contract.connectors.models import ResolvedConnection
    from tai42_contract.states import StateBinding
    from tai42_contract.tools import ToolRunKind

    from tai42_skeleton.app.server import TaiMCP


logger = logging.getLogger(__name__)


class DispatchScope:
    """The handle the ``run_tool`` seam drives to record the run's terminal outcome.

    Invariant every door's dispatch shares: binding UPDATES apply ONLY on a real output, a rule the
    outermost dispatch's :class:`~tai42_skeleton.tools.door_run.DoorRun` owns. :meth:`observe`
    takes the raw in-process result (the MCP edge observes a resume-buffered marker as the
    ``ResumeBuffered`` it carries); :meth:`observe_park` records a suspended park recognized from
    the MCP wire marker by its interaction id. Both forward to the door run when this dispatch is
    the outermost one, and record the park on the runs-index row when one was opened — never for a
    nested dispatch, or with the store OFF.
    """

    def __init__(self, attempt_sink: list[dict[str, Any]] | None = None) -> None:
        """Start with no open run and no door run; ``attempt_sink`` takes a nested call's attempts."""
        self._run: RunRecord | None = None
        self._attempt_sink = attempt_sink
        self._door: DoorRun | None = None

    def observe(self, result: object) -> None:
        """Record the in-process ``result`` on the door run and the runs-index row; a ``RunEnd`` as its output."""
        if isinstance(result, RunEnd):
            result = result.result
        if self._door is not None:
            self._door.observe(result)
        if self._run is not None:
            self._run.observe(result)

    def note_attempt(self, outcome: dict[str, Any]) -> None:
        """Record one attempt's outcome on the run's row, or on the nested call's entry that collects them."""
        if self._run is not None:
            self._run.note_attempt(outcome)
        elif self._attempt_sink is not None:
            self._attempt_sink.append(outcome)

    def note_connection(self, connection: ResolvedConnection) -> None:
        """Record a connection the dispatch used on the run's row; a no-op where no row was opened."""
        if self._run is not None:
            self._run.note_connection(connection_used_record(connection))

    def observe_park(self, interaction_id: str, *, output: object) -> None:
        """Record a park recognized from the MCP wire ``interaction_id`` — never a clean success.

        ``output`` is the serialized result that carried the marker.
        """
        if self._door is not None:
            self._door.observe_park()
        if self._run is not None:
            self._run.observe_park(interaction_id, output=output)


# Armed by a caller that records one nested call of its run on an entry of its own: the next
# dispatch takes the list for its attempts and disarms it for the dispatches inside it.
_call_attempts: ContextVar[list[dict[str, Any]] | None] = ContextVar("tai42_call_attempts", default=None)


@contextmanager
def collecting_call_attempts() -> Iterator[list[dict[str, Any]]]:
    """Collect the attempts of the body's one nested dispatch, never of the dispatches inside it."""
    attempts: list[dict[str, Any]] = []
    token = _call_attempts.set(attempts)
    try:
        yield attempts
    finally:
        _call_attempts.reset(token)


def recorded_by_its_caller() -> bool:
    """Whether the next dispatch is one nested call its caller records on an entry of its own."""
    return _call_attempts.get() is not None


@asynccontextmanager
async def dispatch_scope(
    app: TaiMCP,
    key: str,
    arguments: dict[str, Any] | None = None,
    *,
    run_kind: Callable[[str], Awaitable[ToolRunKind]],
    continues_chain: Sequence[str] | None = None,
    extras: Mapping[str, Any] | None = None,
) -> AsyncIterator[DispatchScope]:
    """Arm the shared run lifecycle around a dispatch of ``key``, yielding its :class:`DispatchScope`.

    The caller drives the yielded scope with the dispatch outcome. The OUTERMOST dispatch — no
    dispatch open around it — is admitted first (:func:`admit_outermost_dispatch`, ``run_kind``
    answering the run kind the dispatched tool declares): refused when no door deposited a
    context, and when its door's ``may_start`` does not hold what it starts. A nested dispatch
    reads none of it.

    Then it opens the :func:`tool_call_frame` for the dispatch (which owns the ambient call
    chain, extras, and — at an outermost run start — the run-delivery identity and address),
    deposits the ambient invoked-tool seam (CARRYING FORWARD any door binding a prior deposit
    left on it, read-then-set), enters the run-attribution stamp and the turn budget, and, at
    the outermost dispatch, the runs-index row: its kind the tool's declared run kind, its tool
    ``key``, its door and the principal and key it acts as off the bound context, its preset where
    ``key`` is a REGISTERED preset with a retained active version. The row's id is deposited on a copy of the
    door's context for the dispatch, so every write staged inside it names its run; nothing
    inside re-deposits it. The row's ``connections`` are every connection the resolver hands out
    inside the dispatch, nested dispatches and their managed requests included: only the outermost
    dispatch notes them. A registered preset also layers its version stamp, nested or not.
    Retry and bound-identity authorization live in the caller's dispatch, not here.

    ``continues_chain`` (the in-process seam keyword forwarded from ``run_tool``) SETS the
    frame's call chain to it and pushes no name, so a continuation dispatch restores the
    parked run's chain; without it the frame PUSHES ``key`` normally. ``extras`` (likewise
    forwarded from ``run_tool``) is set on that frame — ambient and read-only for this
    dispatch, so the started tool reads it and every nested dispatch reads an empty mapping.

    The door/preset binding applies ONCE, around the OUTERMOST dispatch (the door target),
    INDEPENDENT of whether that target is a preset: a preset target merges the carried door
    binding with the preset's OWN binding (door precedence, :func:`merge_bindings`); a plain
    tool target applies the carried door binding alone; a bare preset run applies the preset's
    own binding alone. A NESTED dispatch (the armed guard) applies nothing — a sub-preset's
    own binding never fires, and the door binding is never re-applied. Injections write
    ``arguments`` (in place) before the dispatch, updates apply after a clean success. A dispatch
    that continues a chain starts no run: its updates read its own result alone, and a question
    asked below it keeps none of them.

    The OUTERMOST dispatch opens the door's run (:func:`~tai42_skeleton.tools.door_run.door_run`),
    which applies that binding and opens the run's own empty preset output stage frame stack, so a
    park inside the run sorts the frames it sits under and no stack leaks into another run.
    """
    outermost = outermost_run()
    admitted = await admit_outermost_dispatch(key, run_kind) if outermost else None
    scope = DispatchScope(attempt_sink=None if outermost else _call_attempts.get())
    attempts_token = _call_attempts.set(None)
    prior = current_tool_invocation()
    door_binding = prior.state_binding if prior is not None else None
    invocation_token = set_current_tool_invocation(ToolInvocation(tool_name=key, state_binding=door_binding))
    connection_notes: AbstractContextManager[None] = (
        noting_connections(scope.note_connection) if outermost else nullcontext()
    )
    try:
        # The run entry waits for the outstanding pending saves of the door's subjects first,
        # outside the turn budget (the wait is an earlier save's, not this turn's work); a held
        # subject refuses before the call frame, the budget and the binding are entered.
        async with run_entry_drain():
            # The call frame owns the ambient call chain, extras, and — at an outermost run
            # start — the run-delivery identity and address (read off the completion the door
            # bound before this dispatch). ``continues_chain`` SETS the chain (a continuation
            # dispatch); otherwise the frame PUSHES ``key``.
            with (
                tool_call_frame(name=key, extras=extras, continues_chain=continues_chain),
                stamp_run_attribution(),
                connection_notes,
            ):
                async with turn_budget():
                    manager = app.preset_manager
                    is_preset = manager.is_registered(key)
                    version = manager.active_version(key) if is_preset else None
                    preset_stamp = stamp_preset_attribution(key, version) if version is not None else nullcontext()
                    # The runs-index row encloses the door run, so a failed update is the row's
                    # failure as it is the door's.
                    async with (
                        _outermost_run(admitted, key, version, arguments, scope),
                        _outermost_door_run(
                            app,
                            key,
                            arguments,
                            door_binding,
                            scope,
                            outermost=outermost,
                            run_delivery_id=None if continues_chain is not None else get_run_delivery_id(),
                        ),
                    ):
                        with preset_stamp:
                            yield scope
    finally:
        _call_attempts.reset(attempts_token)
        reset_current_tool_invocation(invocation_token)


@asynccontextmanager
async def _outermost_run(
    admitted: AdmittedRun | None,
    key: str,
    version: int | None,
    arguments: dict[str, Any] | None,
    scope: DispatchScope,
) -> AsyncIterator[None]:
    """Open the runs-index row of an admitted outermost dispatch and deposit its id on the door's context.

    A nested dispatch (``admitted`` ``None``) opens nothing. With the store off the row has no id
    and the door's context stands as it was deposited.
    """
    if admitted is None:
        yield
        return
    async with record_outermost_run(
        kind=admitted.kind,
        door=admitted.context.door,
        principal=acting_principal(),
        key=acting_key(),
        tool=key,
        preset=(key, version) if version is not None else None,
        arguments=arguments,
    ) as run:
        scope._run = run
        if run.run_id is None:
            yield
            return
        with state_context(admitted.context.model_copy(update={"run": run.run_id})):
            yield


@asynccontextmanager
async def _outermost_door_run(
    app: TaiMCP,
    key: str,
    arguments: dict[str, Any] | None,
    door_binding: StateBinding | None,
    scope: DispatchScope,
    *,
    outermost: bool,
    run_delivery_id: str | None,
) -> AsyncIterator[None]:
    """Open an OUTERMOST dispatch's door run on ``scope``, over the door binding merged with the preset's own.

    The preset's own binding merges only when this dispatch is the door target and a registered
    preset. The run input is ``arguments`` itself (an empty dict kept by identity, so an in-place
    injection reaches the dispatch) or a fresh ``{}`` when the door carried none, so a dispatch
    with no arguments never silently skips its injections. ``run_delivery_id`` is the run the dispatch
    starts, ``None`` where it starts none. A NESTED dispatch opens none.
    """
    if not outermost:
        yield
        return
    manager = app.preset_manager
    preset_binding = manager.get_spec(key).state_binding if manager.is_registered(key) else None
    merged = merge_bindings(door_binding, preset_binding)
    run_input = arguments if arguments is not None else {}
    async with door_run(app, merged, run_input, key, run_delivery_id=run_delivery_id) as run:
        scope._door = run
        yield
