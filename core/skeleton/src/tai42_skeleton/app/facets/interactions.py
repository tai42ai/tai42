"""The ``app.interactions`` facade."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Mapping
    from contextlib import AbstractAsyncContextManager

    from tai42_contract.interactions import (
        Ask,
        FormReactionEvent,
        FormShapeError,
        ParkedEntry,
        QuestionFormat,
        RunAnswer,
        SettleVisitClaim,
        ToolHandOver,
        Visit,
        VisitOutcome,
    )
    from tai42_contract.sessions import HandedInput, RecordInputFire
    from tai42_contract.states import StateContext


class InteractionsFacet(_Facet):
    """``app.interactions`` — the ``ask`` facade and the shared ``check_answer`` (``AppInteractions``)."""

    def check_answer(self, question: QuestionFormat, answer: Any) -> Any:
        """Validate ``answer`` against ``question`` — the ONE answer check every door reaches.

        Delegates to :func:`tai42_skeleton.interactions.answer_check.check_answer`: RETURNS
        the answer the consumer receives when it conforms (identical to the input but for a
        FORM, whose conditionally-hidden fields are dropped), raises ``AnswerMismatchError``
        (carrying the failing field's dotted path when located) otherwise.
        """
        from tai42_skeleton.interactions.answer_check import check_answer

        return check_answer(question, answer)

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        """Every FORM field whose value breaks its declared shape — the ONE shape check every surface reaches.

        Delegates to :func:`tai42_skeleton.interactions.form_shapes.form_shape_errors`: one error
        per failing field (a typed kind, its bound and the platform's plain sentence), judged on the
        answer door's own effective schema; ``fields`` restricts it to a step, ``partial`` demands
        nothing. The answer door refuses a FORM answer with the first such error.
        """
        from tai42_skeleton.interactions.form_shapes import form_shape_errors

        return form_shape_errors(question, values, fields=fields, partial=partial)

    def question_format(
        self,
        answer_format: str,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        pages: list[dict[str, Any]] | None = None,
        reactions: dict[str, Any] | None = None,
    ) -> QuestionFormat:
        """The answer-check view of an ask with these arguments (the ``ask`` tool's own parameter names).

        Delegates to :func:`tai42_skeleton.interactions.question_format.question_format`: the stored
        ``format_payload`` minus EXTERNAL's delivery keys, built by the ask door's own mapping.
        """
        from tai42_skeleton.interactions.question_format import question_format

        return question_format(
            answer_format, options=options, schema=schema, data=data, pages=pages, reactions=reactions
        )

    async def react(
        self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, Any]
    ) -> dict[str, Any]:
        """Run an OPEN reacting form's handler for ``event`` with the values filled so far — the ONE reaction seam.

        Delegates to :func:`tai42_skeleton.interactions.reaction.react`: asserts the interaction
        is an open reacting form, type-validates ``partial_values``, runs the asker's
        ``reaction_tool`` under its stored identity with a deadline, validates the returned form
        update, and returns it. STATELESS — nothing durable is recorded or resolved. Raises a
        :class:`~tai42_contract.interactions.FormReactionError` subclass on a closed
        interaction, a malformed request, or a handler failure; its ``reason`` is the door's sentence.
        """
        from tai42_skeleton.interactions.reaction import react

        return await react(interaction_id, event, partial_values)

    async def assert_resume_authorized(self, interaction_id: str) -> None:
        """Authorise the caller to resume/deliver-for ``interaction_id``'s run — or raise.

        Delegates to :func:`tai42_skeleton.interactions.authorization.assert_resume_authorized`:
        passes only inside the platform's own drive of that run — for a chain key, a drive of an
        interaction nested under that chained call — else raises ``ParkResumeUnauthorizedError``.
        """
        from tai42_skeleton.interactions.authorization import assert_resume_authorized

        await assert_resume_authorized(interaction_id)

    async def settle_chained_terminal(self, chain_key: str, result: Any) -> Any:
        """``result`` with the chained stages the current drive holds under ``chain_key`` applied.

        Delegates to :func:`tai42_skeleton.tools.stage_frames.settle_chained_terminal`: a stage's
        refusal is returned as the preset's ``RunFailed``; a ``RunFailed`` passes through.
        """
        from tai42_skeleton.tools.stage_frames import settle_chained_terminal

        return await settle_chained_terminal(chain_key, result)

    def assert_delivery_authorized(self, completion_id: str | None) -> None:
        """Authorise a door delivery-address tool to fire for ``completion_id`` — or raise.

        Delegates to :func:`tai42_skeleton.interactions.authorization.assert_delivery_authorized`:
        passes only inside the platform's own delivery fire for that completion, else raises
        ``ParkDeliveryUnauthorizedError``.
        """
        from tai42_skeleton.interactions.authorization import assert_delivery_authorized

        assert_delivery_authorized(completion_id)

    def redelivery_horizon_seconds(self) -> int:
        """The platform's redelivery retention horizon in seconds (the idle retention TTL)."""
        from tai42_skeleton.interactions.authorization import redelivery_horizon_seconds

        return redelivery_horizon_seconds()

    def callback_url_prefix(self) -> str | None:
        """The absolute prefix every callback URL this platform mints starts with; ``None`` with no public base."""
        from tai42_skeleton.interactions.settings import callback_url_prefix

        return callback_url_prefix()

    @property
    def visit(self) -> Visit:
        """The bound, ``Visit``-typed shared-visit callable — the ONE seam every door drives through.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.visit.visit`, so an in-process door
        or plugin drives a parkable run's cancel / resume / take / start order without importing the
        skeleton.
        """
        from tai42_skeleton.interactions.visit import visit

        return visit

    async def hand_over_record_input(self, fire: RecordInputFire) -> HandedInput:
        """Hand a record's fire to its session or agent target as one input of a session.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.record_input.hand_over_record_input`.
        """
        from tai42_skeleton.interactions.record_input import hand_over_record_input

        return await hand_over_record_input(fire)

    async def hand_over_to_tool(self, fire: ToolHandOver) -> VisitOutcome:
        """Hand a record's fire to its tool target through the one hand-over.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.hand_over.hand_over` for a tool target.
        """
        from tai42_skeleton.interactions.hand_over import hand_over

        return await hand_over(fire)

    @property
    def settle_visit_claim(self) -> SettleVisitClaim:
        """The bound ``SettleVisitClaim`` read: the ids of a visit's resume or take claim no longer open.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.parked_runs.settle_visit_claim`.
        """
        from tai42_skeleton.interactions.parked_runs import settle_visit_claim

        return settle_visit_claim

    def run_answer(self, outcome: VisitOutcome) -> RunAnswer:
        """The ONE run answer a direct door hands back for a visit outcome, discriminated on ``kind``.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.visit.run_answer` — never revealing a
        wrapped secret (the sync door reveals those on its own ``result``).
        """
        from tai42_skeleton.interactions.visit import run_answer

        return run_answer(outcome)

    async def normalise_started(self, value: Any) -> VisitOutcome:
        """Classify a raw start return into a ``started`` :class:`VisitOutcome` over the ambient subject.

        A facade EXPOSURE of :func:`tai42_skeleton.interactions.visit.normalise_started`, for a door
        that ran its start inside its OWN visit and only needs the return classified.
        """
        from tai42_skeleton.interactions.visit import normalise_started

        return await normalise_started(value)

    async def list_parked(self) -> list[ParkedEntry]:
        """Every parked interaction on the current run's subject — the full parked entries."""
        from tai42_skeleton.interactions.parked_runs import list_parked

        return await list_parked()

    async def list_parked_for(self, context: StateContext | None) -> list[ParkedEntry]:
        """Every parked interaction on ``context``'s subject — the door-contract ``$parked`` source."""
        from tai42_skeleton.interactions.parked_runs import list_parked_for

        return await list_parked_for(context)

    def current_fire_identity(self) -> tuple[str, str] | None:
        """The bound execution identity as the ``(runs_as, fingerprint)`` pair a worker job carries, or ``None``."""
        from tai42_skeleton.authz.execution_identity import capture_fire_identity

        runs_as, fingerprint = capture_fire_identity()
        return None if runs_as is None else (runs_as, fingerprint)

    def bound_execution_identity_for_fire(
        self, runs_as: str | None, fingerprint: str | None, *, owner: str
    ) -> AbstractAsyncContextManager[Any]:
        """Bind a schedule fire's ``runs_as`` identity, a key of ``owner``, as the ``schedule`` door."""
        from tai42_kit.backend.schedule_fire import SCHEDULE_DOOR

        from tai42_skeleton.authz.execution import bind_execution_identity

        return bind_execution_identity(runs_as, bound_fingerprint=fingerprint, door=SCHEDULE_DOOR.name, owner=owner)

    def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AbstractAsyncContextManager[Any]:
        """Bind a worker job's carried identity as the ``continuation`` door and deposit its carried context."""
        return _continuation_job_frame(runs_as, fingerprint, context)

    async def resume_parked(self, interaction_id: str, payload: Any = ...) -> VisitOutcome:
        """Resume caller ask ``interaction_id`` with ``payload``, or TAKE its waiting outcome when omitted."""
        from tai42_skeleton.interactions.parked_runs import _TAKE, resume_parked

        return await resume_parked(interaction_id, _TAKE if payload is ... else payload)

    async def cancel_parked(self, ids: list[str]) -> VisitOutcome:
        """Kill the whole run of every parked interaction named in ``ids`` on the current run's subject."""
        from tai42_skeleton.interactions.parked_runs import cancel_parked

        return await cancel_parked(ids)

    @property
    def ask(self) -> Ask:
        """The bound, ``Ask``-typed ``ask`` callable for an in-process plugin.

        Lets a plugin ask a human without importing the skeleton. A facade EXPOSURE of the
        existing helper — its rich signature and return contract are forwarded verbatim, no
        new ask semantics.
        """
        from tai42_skeleton.interactions.helper import ask

        return ask


@asynccontextmanager
async def _continuation_job_frame(
    runs_as: str | None, fingerprint: str | None, context: StateContext | None
) -> AsyncIterator[None]:
    """The ``continuation`` door's bind around a worker job, its carried context deposited when it carries one."""
    from tai42_skeleton.authz.execution import bind_job_identity
    from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR, continuation_state
    from tai42_skeleton.states.context import state_context

    async with bind_job_identity(runs_as, bound_fingerprint=fingerprint, door=CONTINUATION_DOOR.name):
        if context is None:
            yield
            return
        with state_context(continuation_state(context)):
            yield
