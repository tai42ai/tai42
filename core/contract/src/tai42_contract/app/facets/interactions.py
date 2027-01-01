"""The interactions facet: a question asked and answered, a parked run gone on with or ended, and who waits for it."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from tai42_contract.interactions.answer_check import QuestionFormat
from tai42_contract.interactions.asker import Ask
from tai42_contract.interactions.continuation import PARK_COMPLETION_FAILED, RunIdentityUnboundError
from tai42_contract.interactions.models import (
    FormReactionEvent,
    FormShapeError,
    RunEndRecord,
)
from tai42_contract.interactions.run_door import RunDoor
from tai42_contract.interactions.visit import (
    ParkedEntry,
    RunAnswer,
    SettleVisitClaim,
    ToolHandOver,
    Visit,
    VisitOutcome,
)
from tai42_contract.ownership.record_frame import RecordFrame
from tai42_contract.sessions.record_fire import HandedInput, RecordInputFire
from tai42_contract.states import StateContext


@runtime_checkable
class AppInteractions(Protocol):
    """The interactions namespace (``app.interactions``) — the ``ask`` facade and answer check."""

    def check_answer(self, question: QuestionFormat, answer: Any) -> Any:
        """Validate ``answer`` against ``question`` — the ONE answer check every door reaches.

        ``question`` is a :class:`~tai42_contract.interactions.QuestionFormat` (the answer
        format plus its payload — no stored request needed). RETURNS the answer the consumer
        receives when it conforms — identical to the input for every format but FORM: the fields
        hidden by their ``visibleWhen`` conditional (evaluated on the submitted values) are removed, so
        every answer door records the same effective answer. A required field left empty (a blank text it
        does not list as a choice, a list or an object nothing is filled in) is not answered; an optional
        one is a value like any other.
        Raises :class:`~tai42_contract.interactions.AnswerMismatchError` (carrying the failing field's
        dotted path when the fault locates to one) otherwise. The answer door, the callback
        door, a resumed run's ``visit`` and plugins all validate through this one callable so
        every surface applies identical rules per format.
        """
        ...

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        """Every FORM field whose value in ``values`` breaks its declared shape — the ONE shape check.

        ``question`` is a FORM :class:`~tai42_contract.interactions.QuestionFormat`; the check runs
        the same effective schema the answer door applies (per-send option lists, reaction-fed
        choices typed only, fields hidden by their ``visibleWhen`` dropped) plus the platform date
        constraints, and returns at most one :class:`~tai42_contract.interactions.FormShapeError` per
        field (the first broken shape, in schema order) carrying a typed kind, the bound it names
        and the platform's plain sentence. A required field left empty is not answered: it has the
        ``required`` error. An optional one is judged by its value. ``fields`` restricts the
        check to the named top-level properties (one step of a stepped form); ``partial=True`` is a
        mid-form check: nothing is demanded (no ``required`` error) and an absent field is not checked.
        Pure — no store read.
        A surface calls it inside the form before the submit leaves it; the answer door refuses a
        FORM answer with the first error's sentence and field. Raises ``ValueError`` when
        ``question`` is not a FORM carrying an object schema.
        """
        ...

    def question_format(
        self,
        answer_format: str,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        pages: list[dict[str, Any]] | None = None,
        reactions: dict[str, Any] | None = None,
        time_zone: str | None = None,
    ) -> QuestionFormat:
        """The answer-check view of an ask with these arguments (the parameter names are the ``ask`` tool's own).

        The stored ``format_payload`` minus EXTERNAL's delivery keys (``url``, ``verifier``), ready
        for :meth:`check_answer`. Raises ``ValueError`` for an unknown format, an argument not valid
        for the format, or a value of the wrong shape.
        """
        ...

    async def react(
        self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, Any]
    ) -> dict[str, Any]:
        """Run an OPEN reacting form's handler for ``event`` with the partial values — the ONE reaction seam.

        A reacting form names a ``reaction_tool`` and declares its triggers in
        ``format_payload["reactions"]``. Every reaction transport (a channel callback, the in-app
        door) routes one event and the values filled so far here: it asserts the interaction is an
        open reacting form, type-validates ``partial_values`` against the stored schema, runs the
        asker's handler through ``run_tool`` under the stored rebound identity with a deadline,
        validates the returned FORM UPDATE (``values``/``errors`` for declared fields, a ``null``
        value clearing its field, ``options`` for option-bearing fields, adding to the choices the
        form was sent with only where ``reactions.choices`` names the field, ``display`` for
        declared slots), and returns it.
        STATELESS: it never records an answer, resolves the interaction, or rewrites the request.
        A handler that raises or misses the deadline surfaces LOUDLY, never a stale/silent value.
        Raises a :class:`~tai42_contract.interactions.FormReactionError` on a closed interaction, a
        malformed request, or a handler failure; its ``reason`` is the sentence that tells the person
        why, empty for a handler failure
        (:class:`~tai42_contract.interactions.FormReactionHandlerError`).
        """
        ...

    async def assert_resume_authorized(self, interaction_id: str) -> None:
        """Authorise the caller to resume (or deliver an outcome for) ``interaction_id`` — or raise.

        A driver's continuation face and cross-driver chain-delivery tool call this with the id
        they are about to resume/deliver-to, BEFORE producing any outcome, because those tools are
        dispatchable by name at the run-tool door and the MCP edge. Authorised only inside the
        platform's own drive (resume, kill or give-up) of that run: it passes iff the ambient
        run-authorization context names ``interaction_id`` directly (the resume origin), OR the
        interaction's stored run delivery identity matches the ambient one (another interaction of
        the same run), OR ``interaction_id`` is a chain key in the driven interaction's recorded
        chain lineage (a cross-driver chain re-entry of a caller the driven run is nested under) or
        one the driver admits (:meth:`chain_keys_admitted`).
        Raises :class:`~tai42_contract.interactions.ParkResumeUnauthorizedError` for an external
        caller (no origin), an id belonging to another run, or a chain key outside the lineage —
        never a mere presence test. Raises :class:`~tai42_contract.interactions.ParkRunTakenDownError`
        when the ambient drive belongs to a run the platform has taken down.
        """
        ...

    def assert_delivery_authorized(self, completion_id: str | None) -> None:
        """Authorise a door delivery-address tool to fire for ``completion_id`` — or raise.

        A door's out-of-band delivery address is a registered tool the platform's delivery ladder
        fires; the tool calls this at entry with the payload's ``completion_id`` before delivering
        anything. It passes iff the ambient delivery-fire context is set AND equals
        ``completion_id`` — a ``None`` id and a call outside any fire never pass. Raises
        :class:`~tai42_contract.interactions.ParkDeliveryUnauthorizedError` otherwise, so a caller
        naming the address tool directly at the run-tool door or the MCP edge delivers nothing.
        """
        ...

    async def claim_follow_up(self, completion_id: str) -> bool:
        """Claim the start of what follows the run's end ``completion_id``: ``True`` for the first claim alone.

        The platform may run a :class:`~tai42_contract.interactions.RunFollowUp` tool again over the same end;
        the claim stands as long as it may.
        """
        ...

    def redelivery_horizon_seconds(self) -> int:
        """The platform's redelivery retention horizon in seconds.

        The continuation-due record ages out at it and the reaper caps its redelivery backoff at
        it, so no resume redelivery fires past it. A resuming driver derives its own
        resolution-record retention from this value rather than a hard-coded guess.
        """
        ...

    def callback_url_prefix(self) -> str | None:
        """The absolute URL prefix every callback URL this platform mints starts with.

        ``{public base}/api/interactions/callback/``; ``None`` when the deployment configures no
        public base. A component that POSTs an answer to a stored callback URL pins it against this
        prefix first.
        """
        ...

    @property
    def visit(self) -> Visit:
        """The bound, :class:`~tai42_contract.interactions.Visit`-typed shared-visit callable.

        The ONE seam every door drives a parkable run through: it runs the cancel / resume / take /
        start order once for every caller (checks everything before doing anything, cancels,
        resumes or takes at most one action besides cancel, starts the target when nothing was
        resumed, normalises what came back), and returns a
        :class:`~tai42_contract.interactions.VisitOutcome`. A door resolves its own jqs to plain
        values and hands them in; the generic ``list_parked`` / ``resume_parked`` / ``cancel_parked``
        below are thin wrappers over this same seam.
        """
        ...

    async def hand_over_record_input(self, fire: RecordInputFire) -> HandedInput:
        """Hand a record's fire to its ``session`` or ``agent`` target as one input of a session.

        The input is ``fire.built`` where the record's start program built one, else ``fire.default_input``; the fire's
        state binding runs its injections over it, then the one hand-over beside :attr:`visit` writes it, under the
        door context the call runs under. A built input of another shape, or a failed injection, raises before
        anything is written; the input seam's refusals raise as they are.
        """
        ...

    async def hand_over_to_tool(self, fire: ToolHandOver) -> VisitOutcome:
        """Hand a record's fire to its ``tool`` target: the one hand-over drives :attr:`visit` with ``fire`` as given.

        Answers the visit's :class:`~tai42_contract.interactions.VisitOutcome`; the visit's refusals raise as they are.
        """
        ...

    @property
    def settle_visit_claim(self) -> SettleVisitClaim:
        """The bound :class:`~tai42_contract.interactions.SettleVisitClaim` read of a visit's claim.

        Given the :class:`~tai42_contract.interactions.VisitAct` of a resume or take claim whose
        ``committed`` notice a door never saw, it returns the ids no longer open in the interactions
        store. An empty result proves the claim did not commit; a returned id was resolved by some
        door, and the read does not say which.
        """
        ...

    def run_answer(self, outcome: VisitOutcome) -> RunAnswer:
        """The ONE :data:`~tai42_contract.interactions.RunAnswer` a run door hands back for a :class:`VisitOutcome`.

        Discriminated on ``kind``: ``result`` carries the run's own value, ``asks`` the caller ask
        entries the run parked with its re-park sentinel, ``parked`` the sentinel alone, or the
        wait of a step with nothing to answer now, ``none`` nothing. Both the synchronous run-tool door
        and the background submit's parked record shape a run through this ONE callable, so a poller of
        either door reads identical bytes.
        It never reveals a wrapped secret — the sync door reveals those on its own ``result`` and
        every recorder masks its own copy. An ``asks``/``parked`` outcome carrying no sentinel
        raises ``RuntimeError``.
        """
        ...

    async def normalise_started(self, value: Any) -> VisitOutcome:
        """Classify a raw start return into a ``started`` :class:`VisitOutcome` over the ambient subject.

        The same normalisation :meth:`visit` applies to what its ``start`` returned — caller asks,
        a re-park, or a final result — exposed for a door that already ran its start INSIDE its own
        :meth:`visit` (a hook fire whose visit owns the run) and only needs the return classified,
        so its record carries the same park answer both direct doors return.
        """
        ...

    async def list_parked(self) -> list[ParkedEntry]:
        """Every parked interaction on the current run's subject — the full parked entries.

        Reads the ambient run's subject candidates and returns the union over its subject keys,
        de-duplicated, each a :class:`~tai42_contract.interactions.ParkedEntry` with its id, status
        (``asking``/``running``/``finished``/``failed``) and the question/answer fields a
        state-backed entry carries. Oldest first, to the millisecond, ties by id: an ask by its
        ``created_at``, a waiting outcome by when its run ended, an entry with neither last. The same rows a
        door-contract jq reads as ``$parked``.
        """
        ...

    async def list_parked_for(self, context: StateContext | None) -> list[ParkedEntry]:
        """Every parked interaction on ``context``'s subject — the same entries as :meth:`list_parked`.

        A parkable-driving door fetches this over its OWN
        :class:`~tai42_contract.states.StateContext` once and feeds the list to the door-contract
        evaluator as ``$parked``, keeping the contract evaluation a pure function of an injected
        list rather than an ambient read. A ``None`` context has no subject and returns an empty
        list.
        """
        ...

    def current_fire_identity(self) -> tuple[str, str] | None:
        """The bound execution identity as the ``(runs_as, fingerprint)`` pair a worker job carries, or ``None``.

        A backend task enqueued from a run carries this pair onto its worker job, so the job rebinds
        its submitter's identity through the builder; the fingerprint is ``""`` for an account. With
        access control off it is the deployment's own pair. ``None`` when no identity is bound.
        """
        ...

    def current_record_frames(self) -> tuple[RecordFrame, ...]:
        """The records every dispatch in flight here runs under, outermost first; empty under none.

        A backend task enqueued from a run carries them onto its worker job beside
        :meth:`current_fire_identity`, and a deferred call keeps them, so what runs later runs under the
        same records (:meth:`record_frames_bound`).
        """
        ...

    def run_record_frames(self) -> tuple[RecordFrame, ...]:
        """Those of :meth:`current_record_frames` the run in force is itself dispatched under, outermost first.

        What a run stored to go on later keeps: a dispatch the run made of its own has returned by then.
        """
        ...

    def record_frames_bound(self, frames: Sequence[RecordFrame]) -> AbstractContextManager[None]:
        """A ``with`` running a stored run or a worker job under ``frames``, in place of those around it.

        Entered inside the frame that binds its identity (:meth:`continuation_job_frame`).
        """
        ...

    async def note_waited_under(self, key: str, *, for_seconds: int) -> None:
        """Note under ``key`` that its attempt waited for a person's answer, for :meth:`waited_under` to read.

        A dispatcher whose caller waits in another process names its attempt by ``key``, and has the note stand
        ``for_seconds``, longer than that caller may wait.
        """
        ...

    async def waited_under(self, key: str) -> bool:
        """Whether the attempt of ``key`` waited for a person's answer (:meth:`note_waited_under`), however it ended."""
        ...

    def bound_execution_identity_for_fire(
        self, runs_as: str | None, fingerprint: str | None, *, owner: str
    ) -> AbstractAsyncContextManager[Any]:
        """An ``async with`` binding a schedule fire's identity, as the ``schedule`` door.

        A scheduled fire has no live caller: the schedule's job carries its ``runs_as`` key and
        per-mint ``fingerprint`` (none for a schedule created with access control off) and the worker
        binds them here; ``owner`` is the schedule's owner as it is at the fire, whose key it must be.
        With access control off the deployment's own identity is bound, whatever the job carries;
        with it on, the identity rebuilt from the key's live grants. Raises, the body never entered,
        when it cannot be bound: the fire does not run.
        """
        ...

    def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AbstractAsyncContextManager[Any]:
        """An ``async with`` running a task's or a callback's worker job as the ``continuation`` door.

        Binds the identity the job carries from its submitter as :meth:`bound_execution_identity_for_fire`
        does, refused for the ``continuation`` door, and deposits ``context`` — the state context the
        job carries — under the ``continuation`` door, its candidates, thread and actor kept; a
        ``None`` context deposits nothing. With access control on, a job carrying no identity fails
        with an internal error, never the door's refusal: its enqueue bypassed the capture.
        """
        ...

    async def resume_parked(self, interaction_id: str, payload: Any = ...) -> VisitOutcome:
        """Resume a parked caller ask with ``payload``, or TAKE its waiting outcome when omitted.

        With ``payload`` given it resumes the ``asking`` caller ask ``interaction_id`` and returns
        the resumed run's normalised outcome; with ``payload`` omitted it TAKES a ``finished``
        entry's waiting outcome (``kind="result"``) or re-raises a ``failed`` one as
        :class:`~tai42_contract.interactions.ParkableRunFailedError`. A live inline receiver, so the
        resumed run's terminal is returned inline rather than delivered out of band.
        """
        ...

    async def cancel_parked(self, ids: list[str]) -> VisitOutcome:
        """Kill the whole run of every parked interaction named in ``ids`` on the current run's subject.

        Each id is torn down through the one teardown seam, which takes the whole run down: every open
        ask of the run, nested runs included and the callers waiting on it; nothing of the run is
        resumed and nothing is said to the person (the channel that delivered an ask releases what it
        held for it, and a door that started the run is delivered ``withdrawn`` once); returns a
        :class:`~tai42_contract.interactions.VisitOutcome` naming the ids cancelled. An id outside
        the run's own parked list raises :class:`~tai42_contract.interactions.ParkedEntryGoneError`
        with nothing cancelled.
        """
        ...

    async def caller_questions(self, interaction_ids: Sequence[str]) -> list[str]:
        """Those of ``interaction_ids`` that are open now and asked of the caller, in the order given.

        An id the platform holds no open question for is left out.
        """
        ...

    async def kill_park(self, interaction_id: str, *, reason: str, terminal: str = PARK_COMPLETION_FAILED) -> bool:
        """Take down the run that is parked on ``interaction_id``, a question or a chained call; whether one was.

        The run ends for ``reason`` with every question of it and every wait of its own, and its door is delivered
        ``terminal`` once: ``withdrawn`` for a deliberate take-down. A run of another door that waits for it is told
        the step it waited for failed, and goes on. What cannot end now is ended by the platform later.
        """
        ...

    async def kill_run_if_pending(
        self, run_delivery_id: str, *, reason: str, terminal: str = PARK_COMPLETION_FAILED
    ) -> bool:
        """Take down the run ``run_delivery_id`` as :meth:`kill_park` does, where it stands parked; whether it did.

        A run stands parked where a question of it has no answer or a chained call it waits for has not ended.
        """
        ...

    async def abort_parked_step(self, interaction_id: str, *, reason: str) -> bool:
        """End the one step that is parked on ``interaction_id`` for ``reason``, its run going on; whether one was.

        For a step others wait for: its questions are withdrawn, it ends aborted, and every run that waits for it is
        told the call failed and goes on, each run's own end going to its own door. A run the step itself waited on ends
        too, its questions withdrawn, where no other run waits on it. No run's end is delivered for the step itself.
        What cannot end now, or a waiting run that has not parked yet, is seen to by the platform later.
        """
        ...

    async def withdraw_question(self, interaction_id: str) -> bool:
        """Withdraw the question ``interaction_id`` its asker left; whether there was one to withdraw.

        Only for a question no run waits on or will wait on: no run is ended or told of it. A question a run may be
        parked on, or may yet park on, is ended with :meth:`abort_parked_step`.
        """
        ...

    def chain_keys_admitted(self, chain_keys: Sequence[str]) -> AbstractContextManager[None]:
        """Admit, inside the platform's own drive, a fire towards the chained calls ``chain_keys``, outermost first.

        A question records the chained calls it was asked under. A run may come to wait on a question asked before
        it, which recorded nothing of the run's own chain. Whoever tells such a run of the end it waits for names
        here the key the run waits under and those of the chained calls the run is itself nested in, around that
        fire alone.

        The keys are admitted beside the chained calls the driven question recorded, for what runs inside this
        context. Outside a platform drive nothing is admitted: :meth:`assert_resume_authorized` refuses the fire as
        it does any external caller.
        """
        ...

    async def record_waiter(self, chain_key: str, door: RunDoor, *, until: datetime | None) -> None:
        """Keep ``door``, that of the run that waits under ``chain_key``, for as long as a wait to ``until`` may last.

        Written before the step that run waits for lists it. The run goes on and ends under this door, a kill of the
        run and an erase of its subject reach the wait through it, and a merge of its subject moves it. A key already
        held keeps the door it has. ``until`` is ``None`` for a wait with no deadline.
        """
        ...

    async def keep_waiter(self, chain_key: str, *, until: datetime | None) -> None:
        """Keep the door held under ``chain_key`` as long as a wait to ``until`` may last, never shorter than it stands.

        A key that holds none is left.
        """
        ...

    async def forget_waiter(self, chain_key: str) -> None:
        """Drop the door held under ``chain_key``: its run was served, or went on without the call. A no-op for none."""
        ...

    def owe_delivery(self) -> None:
        """Say that the resume driven now leaves a waiting run untold of its end, one that has not parked yet.

        For a resume somebody waits for inline, whose value goes to that receiver all the same: the platform keeps the
        answer owed in place of closing it, and delivers it again at once, with nobody waiting inline, for what is
        left to tell.

        Raises:
            RuntimeError: No resume is driven here that somebody waits for inline.
        """
        ...

    def waiter_frame(self, chain_key: str, *, unbound: bool = False) -> AbstractAsyncContextManager[None]:
        """An ``async with`` going on as the run that waits under ``chain_key``, under the door held for it.

        Its execution identity is bound as the ``continuation`` door, its delivery, deferred binding and state context
        are in force, and its door's caller-ask landing with no holder standing. What is driven inside is told the
        platform redelivers it: nobody waits inline for what the run comes to. With no door held, nothing of the
        surrounding run's delivery, binding or subject is in force.

        An identity that cannot be bound raises :class:`~tai42_contract.interactions.RunIdentityUnboundError`, the
        body never entered. ``unbound`` leaves it unbound, for such a run to be ended in the rest of its frame.
        """
        ...

    async def deliver_run_end(
        self, end: Any, chain_key: str, *, refusal: RunIdentityUnboundError | None = None
    ) -> None:
        """Deliver ``end``, what the run that waited under ``chain_key`` came to, to whoever reads it.

        Where a door answered a question nested in that run and waits inline for the outcome, ``end`` is that door's to
        read, a wait (a :class:`~tai42_contract.interactions.ParkSignal`) included. Else a wait is delivered nothing,
        and an end goes to the door held for the run.

        A :class:`~tai42_contract.interactions.RunEnd` or a :class:`~tai42_contract.interactions.RunFailed` is
        delivered under the run it names, any other value, and one that names none, as the end of the door's run; only
        a bare value has the door's deferred state binding applied. It goes to the door's address, else waits on the
        door's subject, else, as with no door held, is logged and dropped. One end delivered again under one run lands
        once. A run taken down meanwhile is delivered nothing. Called inside :meth:`waiter_frame`.

        ``refusal``: the run was ended for its own identity's refusal. A run with no identity starts nothing, so its
        address is told nothing: the failure waits on the door's subject, and is logged.
        """
        ...

    async def settle_chained_terminal(self, chain_key: str, result: Any) -> Any:
        """Return a chained run's terminal ``result`` with the output stages captured for ``chain_key`` applied.

        A chained run's end is settled through this once, as its driver records it: the output stages
        of the preset dispatches its park sat under, captured at the park for the routing keyed
        ``chain_key``, apply in order, innermost first. A stage that refuses the result settles it
        to a :class:`~tai42_contract.interactions.RunFailed` naming the preset. With no stages
        captured for the key the result is returned unchanged. A state binding or a follow-up in
        force that names ``chain_key`` as its run is the call's own: the binding's updates apply and
        the follow-up is started over a good end.
        """
        ...

    def capture_run_end_record(self) -> RunEndRecord:
        """Return the end record of the run that parks here, for its driver to store with the park.

        Captured at each park of the run. The run keeps one identity for life, whoever drives it: that of
        the record bound for it (:meth:`run_end_record_bound`), else that of the run the deferred state
        updates in force belong to, else the identity in force. Only the identity a question is stored
        under follows a caller that took the run over.

        A nested run (:func:`~tai42_contract.interactions.open_nested_run_face`) keeps the record of its
        first park at every later one. With no record bound, its driver stores that first record again: a
        capture made there would name the run that started it.

        The record keeps the output stages of every chained call a question asked here names, and of
        every chained call of a bound record. The record of a nested run says so and names an id of the
        run's own, under which its end is delivered where the run that started it does not wait for it;
        it keeps as terminal stages those of the preset dispatches that run made around it, innermost
        first. A run driven under its bound record is nested where that record says so: it is not
        nested in the run that answers it, though its face be opened in that run's.
        """
        ...

    def run_end_record_bound(self, record: RunEndRecord) -> AbstractContextManager[None]:
        """Bind ``record`` around the drive of its run.

        A question the run asks inside keeps that run's output stages. The deferred state updates of the
        question driven are in force inside only where they belong to the run of ``record``; with no
        question driven, none are.

        The record of a nested run is bound around the settling of its end and not around its drive:
        what it asks keeps the state updates of the run that started it, which are not its own.
        """
        ...

    async def settle_run_end(self, result: Any) -> Any:
        """Return ``result``, the end of the run in force, shaped by that run's own output stages.

        Inside a bound record the run is the record's, else the one whose question is driven. The
        deferred state updates in force, which belong to it, then read the shaped end. A stage that
        refuses the result settles it to a :class:`~tai42_contract.interactions.RunFailed` naming the
        preset, with no update. A ``RunFailed`` and a pause are returned unchanged, as is every result
        with no run driven. A resume hands the settled end back as a
        :class:`~tai42_contract.interactions.RunEnd`, to which the platform applies nothing more.
        """
        ...

    @property
    def ask(self) -> Ask:
        """The bound, :class:`~tai42_contract.interactions.Ask`-typed ``ask`` callable.

        An in-process plugin asks a human without importing the skeleton:
        ``await tai42_app.interactions.ask(question, ..., mode="async",
        expiry_at=...)``. The return shape is the ``Ask`` contract's:
        ``mode="sync"`` returns an :class:`~tai42_contract.interactions.AskAnswer`,
        ``mode="async"`` returns a ``SuspendedInteraction``. Its full call signature is the ``Ask``
        Protocol's, including the per-ask ``on_mismatch`` digression policy and
        the ``wording`` catalogue a channel-delivered ask carries. A facade
        EXPOSURE of the skeleton helper through the already-typed Protocol — no new
        ask semantics.
        """
        ...
