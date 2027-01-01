"""The states facet's unit of work: a scope's writes staged and projected, saved early or committed, or discarded."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from tai42_contract.states.models import ApplyResult, StateBatchWrite, UnitCommitResult
from tai42_contract.tools.retry import RetryLevel


class StateUnitClosedError(RuntimeError):
    """The unit of work was already committed or discarded; it accepts no further staging or commit."""


class StateUnitSaveFailedError(StateUnitClosedError):
    """A save of the unit's staged writes failed before its commit; the unit ended there, its staging dropped.

    Its cause is the error the save failed with, whose text the message carries.
    """


@runtime_checkable
class StateUnit(Protocol):
    """A unit of work over the states facet: a scope's writes staged and projected, committed once, or discarded.

    A caller opens a unit for a scope it owns and stages write sets against it. Each staged
    batch is validated and projected exactly the way a committed apply would be — guards, the
    path ops, the composing-shape rule and the whole-document schema, the SAME applier — but
    lands in the unit's staging, not the store. While the unit is bound to the caller's scope,
    every facet read of a subject the unit has staged is served from the projection (the
    committed document overlaid with the unit's staged deltas in order, on a monotonic
    provisional sequence), so the scope reads its own staged writes while every other scope
    still sees the store's committed document. A staged write set may hold some of its writes
    until the conversation turn lands with the run's reply (``stage``'s ``on_outcome``), all or
    nothing with the writes it projects. ``defer_call`` stages a tool call to run after the unit's
    writes apply; ``defer_call_on_outcome`` holds a call until the turn lands with the reply.
    ``commit`` writes the staged batches and calls durably as one pending save, applied after the
    caller returns in per-subject order, and what is held in the same transaction. ``discard``
    drops the staging.

    A unit may be saved before its commit (:meth:`~tai42_contract.app.facets.AppStates.save_staged`):
    what it has staged so far is written as a pending save of its own, which every other scope reads
    from then on, and the unit stays open. A read or a stage after it starts from the store, and
    ``commit`` writes what was staged since. The deferred calls and what is held for the reply stay
    with the unit until its commit. A save that fails ends the unit: its staging is dropped, and
    every later use of it raises :class:`StateUnitSaveFailedError`.

    A unit neither committed nor discarded by the end of its scope is discarded by the scope
    teardown, an error the caller logs.
    """

    async def stage(
        self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> list[ApplyResult]:
        """Stage one write set: project ``writes`` and hold ``on_outcome``, all or nothing; the per-write results.

        Each of ``writes`` is validated and projected exactly as
        :meth:`~tai42_contract.app.facets.AppStates.apply` /
        :meth:`~tai42_contract.app.facets.AppStates.apply_template_jq` would apply it, over the
        unit's current projection, and returns its provisional :class:`ApplyResult` (a re-staged
        ``op_id`` — already staged here or already committed for the same state and surviving
        subject — answers ``applied=False`` without touching the projection, mirroring the ledger
        at commit). The whole-document schema is
        checked once per touched subject, on the document the batch's last write for it leaves, so
        a batch is accepted or refused as one multi-op ``apply`` would be. No store write happens.

        Each of ``on_outcome`` is held to be applied when this conversation turn lands with the
        run's reply, with that landing's delivery status (the first one announced). Any run of the
        turn may hold, a parked one that resumed included; a deferred call may not, since the reply
        of the turn it was deferred in may have landed already. A turn that
        lands without the run's reply (``error``, merged, superseded) finishes them unmade; a turn
        that parks settles them on the record that carries its reply. Until they are applied they
        hold up every other turn's work on their subjects but nothing inside this turn, and nothing
        at all while the turn is parked: a read of their subject sees the record without them. Each
        names an ``update``-purpose ``template_jq`` program and carries an input object without the
        :data:`~tai42_contract.states.OUTCOME_STATUS_KEY` key: the platform sets the landing's
        delivery status there when it applies the write. Each is validated as a projected write is
        — state, subject, program, ``op_id``, origin, and the program's declared params with the
        outcome key counted as present — but not projected: its input is complete only at the
        outcome. A held write with an ``op_id`` lands once per state and surviving subject however
        often it is held; one without is applied each time it is held. ``commit`` writes the held
        writes in the same store transaction as the pending save; ``discard`` drops them with the staging.

        Any error raises loudly and leaves nothing of the set staged or held: a validation,
        composing-shape or schema error of ``writes``, and
        :class:`~tai42_contract.states.errors.OutcomeWriteRefusedError` when ``on_outcome`` is given
        and the run has no reply whose outcome could arrive (no state context, no turn id, or a
        deferred call) or a write cannot take the outcome. A committed or
        discarded unit raises :class:`StateUnitClosedError`.
        """
        ...

    async def commit(self) -> UnitCommitResult:
        """Write the staged batches and deferred calls durably as ONE pending save in one store transaction.

        The batches are those staged since the unit was last saved, or all of them. Returns their
        provisional results; the save is applied after the caller returns, in
        per-subject order, and every later reader of its subjects waits for it. Validation already
        ran at stage. A state of the staging or of the held writes that was deleted since refuses the whole
        commit with :class:`~tai42_contract.ownership.HeldNameGoneError`, nothing written. A committed or
        discarded unit raises :class:`StateUnitClosedError`.
        """
        ...

    async def defer_call(
        self, tool: str, arguments: dict[str, Any], *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> None:
        """Stage a call of ``tool`` with ``arguments``, at ``retry``, to run after the unit's pending save applies.

        Captured with the caller's execution identity, state context, run attribution and the records it
        runs under; dropped with the unit on discard. Raises
        :class:`~tai42_contract.states.errors.DeferredCallRefusedError` when the tool is not
        registered or the arguments are not plain JSON.
        """
        ...

    async def defer_call_on_outcome(
        self, tool: str, arguments: dict[str, Any], *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> None:
        """Capture ``tool`` with ``arguments`` to run when this turn's reply reaches its first announced status.

        That delivery status is handed in the arguments under ``status``
        (:data:`~tai42_contract.states.OUTCOME_STATUS_KEY`). Captured as :meth:`defer_call` captures
        it; a turn that lands without the run's reply drops it unrun. ``commit`` writes it in the
        same store transaction as the pending save; ``discard`` drops it with the staging.

        Raises :class:`~tai42_contract.states.errors.OutcomeWriteRefusedError` off a conversation
        turn, inside a deferred call, or when ``arguments`` already carries ``status``, and
        :class:`~tai42_contract.states.errors.DeferredCallRefusedError` as :meth:`defer_call` does;
        a committed or discarded unit raises :class:`StateUnitClosedError`.
        """
        ...

    async def discard(self) -> None:
        """Drop the unit's staging without writing; what was saved before stays written.

        A committed or discarded unit raises :class:`StateUnitClosedError`.
        """
        ...
