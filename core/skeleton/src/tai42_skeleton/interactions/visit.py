"""The shared visit — the ONE seam every door drives a parkable run through.

A door (a conversation route, a hook, a schedule, a direct run-tool call, an agent SSE stream)
resolves its own jqs to plain values and hands them to :func:`visit`, which runs the whole
cancel / resume / take / start order ONCE for every caller, in this fixed order:

1. Check EVERYTHING before doing anything — every id names a live entry of the run's own
   parked list, its subject's parks (for a run that addresses no subject, the caller asks it names
   that are parked on none); ``cancel`` ∩ ``resume`` is refused; resume items are all ``to="caller"``, ``asking``
   and belong to ONE held run; a take is one, alone; a payload on a ``finished``/``failed`` entry is refused;
   each resume payload passes the ask's declared answer check; a resume carrying non-empty extras is
   refused; the start's extras keys are declared by the target. A structural refusal or an answer
   mismatch raises with NOTHING cancelled and NOTHING resumed.
2. Cancel — each id through the one whole-run kill seam.
3. Resume or take (at most one action besides cancel) — a resume claims the answer atomically and
   drives the continuation INLINE through the one delivery chokepoint
   (:func:`~tai42_skeleton.interactions.continuation.drive_and_deliver`); a take atomically claims a
   waiting outcome (``finished`` → its result, ``failed`` → re-raised as
   :class:`~tai42_contract.interactions.ParkableRunFailedError`).
4. Start — only when nothing was resumed or taken and ``start`` is not ``None``: ``await
   start(extras)`` under the door's ``state_binding`` (deposited as a
   :class:`~tai42_contract.tools.ToolInvocation` ONLY here, never around a resume/take/cancel
   continuation).
5. Normalise what came back (from a start or a resume) into caller asks / a re-park / a final
   result — classified PER ASK from the sentinel's two id lists (a ``SuspendedInteraction``) or the
   store's ``to`` and what the runs on the way hand on (a ``ResumeBuffered``), never one representative ask.

The delivery of a resumed run's terminal is the platform's, settled by ``receives_outcome`` inside
the chokepoint: a live inline receiver gets it RETURNED (nothing fired); a receiver-less caller (a
hook or a schedule resuming a ``to="caller"`` entry) has none, so the chokepoint fires the run's
address or subject-tracks it.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_WITHDRAWN,
    AnswerFormat,
    AnswerMismatchError,
    FormReactionClosedError,
    InteractionResponse,
    NoRunResult,
    ParkableRunFailedError,
    ParkedEntry,
    ParkedEntryGoneError,
    QuestionFormat,
    ResumeBuffered,
    ResumeHandedOff,
    ResumeItem,
    RunAnswer,
    RunAsksAnswer,
    RunNoneAnswer,
    RunParkedAnswer,
    RunResultAnswer,
    SuspendedInteraction,
    TakeItem,
    UndeclaredExtrasKeyError,
    VisitAct,
    VisitOutcome,
    VisitRequestError,
    current_caller_ask_landing,
    declare_holder_caller_ask_landing,
)
from tai42_contract.states import StateContext
from tai42_contract.tools import ToolInvocation, reset_current_tool_invocation, set_current_tool_invocation
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.deployment import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.caller_questions import caller_questions, questions_behind_answer
from tai42_skeleton.interactions.continuation import drive_and_deliver
from tai42_skeleton.interactions.continuation_timing import continuation_due_timing
from tai42_skeleton.interactions.kill import kill_park
from tai42_skeleton.interactions.reaction import (
    SubmittedCheckRejectedError,
    enforce_submitted_check,
)
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import InteractionStore, park_subject_candidates, response_json
from tai42_skeleton.runs.chokepoint import note_resumed_interaction
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.drain import run_entry_drain
from tai42_skeleton.utils.finite_json import UnstorableJsonError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping

    from tai42_contract.interactions import InteractionRequest
    from tai42_contract.states import SubjectCandidates
    from tai42_contract.states.binding import StateBinding


# Recorded as the answerer of a caller resume: the resolving run, not a human.
CALLER_RESUMED_BY: Final[str] = f"{PLATFORM_PROVENANCE_PREFIX}caller"

# What ``visit`` classifies a start/resume return into (the ``VisitOutcome.kind`` values).
_Kind = Literal["result", "asks", "parked", "none"]
# What a parked outcome stands on: the re-park sentinel, or the wait of a step with nothing to answer now.
_Wait = SuspendedInteraction | ResumeBuffered


async def visit(
    *,
    target_name: str,
    cancel: list[str],
    resume: list[ResumeItem | TakeItem],
    start: Callable[[Mapping[str, Any]], Awaitable[Any]] | None,
    extras: Mapping[str, Any],
    state_binding: StateBinding | None = None,
    binding_owner: str | None = None,
    receives_outcome: bool = True,
    on_act: Callable[[VisitAct], Awaitable[None]] | None = None,
) -> VisitOutcome:
    """Drive one door's parkable run through the shared cancel / resume / take / start order.

    See the module docstring for the exact order. Returns a :class:`VisitOutcome`; raises a
    :class:`~tai42_contract.interactions.VisitRequestError` /
    :class:`~tai42_contract.interactions.AnswerMismatchError` /
    :class:`~tai42_contract.interactions.ParkedEntryGoneError` /
    :class:`~tai42_contract.interactions.UndeclaredExtrasKeyError` from the pre-check with nothing
    cancelled and nothing resumed, or a :class:`~tai42_contract.interactions.ParkableRunFailedError`
    from a take of a ``failed`` outcome. A cancel takes the whole run down — every open ask of the
    run, nested runs and the callers waiting on it; nothing of the run is resumed — so a resume of
    another park of that run in the same visit is refused with
    :class:`~tai42_contract.interactions.ParkedEntryGoneError`.

    ``on_act`` is awaited at each point the visit acts, as
    :class:`~tai42_contract.interactions.VisitAct` states: before the cancels, before and after each
    resume or take claim, and before the start — never during the pre-check or the run-entry drain.
    """
    resumes = [item for item in resume if isinstance(item, ResumeItem)]
    takes = [item for item in resume if isinstance(item, TakeItem)]

    store = InteractionStore(interactions_settings().key_prefix) if interactions_store_configured() else None
    ctx = current_state_context()
    candidates = ctx.addressed_subjects() if ctx is not None else None

    # --- 1. Check EVERYTHING before doing anything. ---
    parked, effective_answers = await _pre_check(
        store, candidates, target_name=target_name, cancel=cancel, resume=resume, extras=extras
    )

    # --- Run entry: the subject's outstanding pending saves (records and deferred calls) finish
    #     before anything is cancelled, resumed, taken or started; a held subject refuses here. ---
    async with run_entry_drain():
        # --- 2. Cancel (each id → the one whole-run kill seam). ---
        if cancel and on_act is not None:
            await on_act(VisitAct(action="cancel", interaction_ids=tuple(cancel), phase="before"))
        cancelled = await _cancel_all(store, cancel, parked)

        # --- 3/4/5. At most one action besides cancel, then normalise what came back. ---
        if resumes:
            result = await _drive_resumes(
                store, candidates, resumes, parked, receives_outcome, effective_answers, on_act
            )
            kind, value, asks, suspended = await _normalise(store, candidates, result, answered=resumes[-1].id)
            return VisitOutcome(
                action="resumed", cancelled=cancelled, kind=kind, result=value, asks=asks, suspended=suspended
            )
        if takes:
            value = await _take_one(store, takes[0], on_act)
            return VisitOutcome(action="taken", cancelled=cancelled, kind="result", result=value)
        if start is not None:
            if on_act is not None:
                await on_act(VisitAct(action="start", interaction_ids=(), phase="before"))
            started = await _run_start(target_name, start, extras, state_binding, binding_owner)
            kind, value, asks, suspended = await _normalise(store, candidates, started)
            return VisitOutcome(
                action="started", cancelled=cancelled, kind=kind, result=value, asks=asks, suspended=suspended
            )
        return VisitOutcome(action="none", cancelled=cancelled, kind="none")


# --- the pre-check ---------------------------------------------------------------------


async def _pre_check(
    store: InteractionStore | None,
    candidates: SubjectCandidates | None,
    *,
    target_name: str,
    cancel: list[str],
    resume: list[ResumeItem | TakeItem],
    extras: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Check the whole visit before anything acts; answer the parked index and the effective answers.

    Every raise here leaves the store untouched: nothing is cancelled and nothing is resumed.
    """
    resumes = [item for item in resume if isinstance(item, ResumeItem)]
    takes = [item for item in resume if isinstance(item, TakeItem)]
    if resume and extras:
        raise VisitRequestError("resume_extras", "a resume carries no extras — extras are for a start only")
    overlap = sorted(set(cancel) & {item.id for item in resume})
    if overlap:
        raise VisitRequestError(
            "cancel_resume_overlap", f"an id cannot be both cancelled and resumed in one visit: {overlap}"
        )
    if resumes and takes:
        raise VisitRequestError(
            "multi_run", "a visit resolves one held run: a live resume and a settled take cannot share one visit"
        )
    if len(takes) > 1:
        raise VisitRequestError(
            "multi_run",
            f"a visit resolves one held run: one waiting outcome is taken per visit, not {len(takes)}",
        )

    named = [*cancel, *(item.id for item in resume)]
    parked = await _parked_index(store, candidates, named) if named else {}
    for iid in named:
        if iid not in parked:
            raise ParkedEntryGoneError(f"interaction {iid!r} is not parked on this run's subject")
    effective_answers = _check_resumes(resumes, parked)
    if store is not None and len(resumes) > 1:
        await _check_one_run(store, resumes)
    _check_takes(takes, parked)
    if extras:
        await _assert_extras_declared(target_name, extras)
    # The caller-resume path is an answer door: enforce the consumer's server-side ``submitted``
    # check for every resumed reacting form here, in the pre-check phase, so an unvetted
    # reaction-fed value is refused BEFORE anything is cancelled or resumed — exactly as the
    # authenticated and callback answer doors enforce it.
    await _enforce_resume_submitted(resumes, parked, effective_answers)
    return parked, effective_answers


def _check_resumes(resumes: list[ResumeItem], parked: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Raise for any resume item that is not a live ``to="caller"``, ``asking`` ask.

    Every entry exists (the id guard already ran). A ``to="user"`` id, a payload on a
    ``finished``/``failed`` entry, a payload the ask's declared answer format rejects, or an answer
    the store cannot hold and read back each raise here BEFORE anything is cancelled or resumed.

    Returns the EFFECTIVE answer per resume id — what ``check_answer`` returns for the ask's
    format (identical to the raw payload for every format but FORM, whose conditionally-hidden
    fields are dropped here once). The resume drive records and delivers this value, so every
    answer door records the same effective answer.
    """
    effective_answers: dict[str, Any] = {}
    for item in resumes:
        entry = parked[item.id]
        if entry.get("to") == "user":
            raise VisitRequestError(
                "user_ask_in_resume", f"interaction {item.id!r} was sent to the user; a caller can never resume it"
            )
        status = entry["status"]
        if status in ("finished", "failed"):
            raise VisitRequestError(
                "finished_payload", f"interaction {item.id!r} already resolved ({status}); a payload cannot resume it"
            )
        if status != "asking":
            raise ParkedEntryGoneError(f"interaction {item.id!r} is no longer asking (status {status!r})")
        answer = check_answer(
            QuestionFormat(
                answer_format=AnswerFormat(entry["answer_format"]),
                format_payload=entry.get("format_payload"),
                time_zone=entry.get("time_zone"),
            ),
            item.payload,
        )
        try:
            response_json(_caller_response(item.id, answer))
        except UnstorableJsonError as exc:
            raise AnswerMismatchError(str(exc)) from exc
        effective_answers[item.id] = answer
    return effective_answers


async def _check_one_run(store: InteractionStore, resumes: list[ResumeItem]) -> None:
    """Raise unless every resume item was asked by ONE held run: one delivery id and one ``asked_by`` chain.

    A nested run asks under the delivery id of the run that started it, so the chain tells the two apart.
    """
    runs: set[tuple[str | None, tuple[str, ...]]] = set()
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        for item in resumes:
            state = await store.get_state(r, item.id)
            if state is None:
                raise ParkedEntryGoneError(f"interaction {item.id!r} vanished before its resume claim")
            runs.add((state.request.run_delivery_id, tuple(state.request.asked_by)))
    if len(runs) > 1:
        raise VisitRequestError(
            "multi_run", "resume items must belong to ONE held run (same run_delivery_id and asked_by)"
        )


def _caller_response(interaction_id: str, answer: Any) -> InteractionResponse:
    """The response a caller's resume of ``interaction_id`` with ``answer`` records."""
    return InteractionResponse(
        interaction_id=interaction_id, answer=answer, answered_by=CALLER_RESUMED_BY, answered_at=_now()
    )


async def _enforce_resume_submitted(
    resumes: list[ResumeItem], parked: dict[str, dict[str, Any]], effective_answers: dict[str, Any]
) -> None:
    """Run the server-side ``submitted`` check for every resumed reacting FORM before anything resolves.

    A caller-resume records an answer, so a reaction-fed choice field (type-checked only at the schema
    facet) must meet the consumer's submit check here too — through the one :func:`enforce_submitted_check`
    chokepoint, the same the other answer doors use. A no-op for a plain (non-reacting) resume. A handler
    that declines refuses the whole visit (``submitted_rejected``, nothing resolved); a form no longer open
    is a gone entry; a handler that raises or times out surfaces loudly (nothing resolved).
    """
    for item in resumes:
        entry = parked[item.id]
        try:
            await enforce_submitted_check(
                item.id,
                AnswerFormat(entry["answer_format"]),
                entry.get("format_payload"),
                effective_answers[item.id],
            )
        except SubmittedCheckRejectedError as exc:
            raise VisitRequestError("submitted_rejected", str(exc)) from exc
        except FormReactionClosedError as exc:
            raise ParkedEntryGoneError(f"interaction {item.id!r} is no longer an open form: {exc}") from exc


def _check_takes(takes: list[TakeItem], parked: dict[str, dict[str, Any]]) -> None:
    """Raise for any take whose entry is not a resolved (``finished``/``failed``) waiting outcome."""
    for item in takes:
        status = parked[item.id]["status"]
        if status not in ("finished", "failed"):
            raise VisitRequestError(
                "finished_payload", f"interaction {item.id!r} has no waiting outcome to take (status {status!r})"
            )


async def _assert_extras_declared(target_name: str, extras: Mapping[str, Any]) -> None:
    """Raise :class:`UndeclaredExtrasKeyError` for any extras key the target does not declare reading."""
    declared = await tai42_app.tools.declared_extras(target_name)
    undeclared = sorted(set(extras) - set(declared))
    if undeclared:
        raise UndeclaredExtrasKeyError(
            f"tool {target_name!r} does not declare extras keys {undeclared} (declared: {sorted(declared)})"
        )


# --- the parked-list hand-over -------------------------------------------------


async def _parked_index(
    store: InteractionStore | None, candidates: SubjectCandidates | None, ids: list[str]
) -> dict[str, dict[str, Any]]:
    """The run's own parked list as ``{id: entry}``.

    Every park of the subject the run addresses; for a run that addresses none, those of ``ids`` that
    are caller asks parked on no subject.
    """
    if store is None:
        return {}
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        if candidates is None:
            entries = await store.caller_asks_without_subject(r, ids)
        else:
            entries = await store.list_parked_for(r, candidates)
    return {entry["id"]: entry for entry in entries}


# --- cancel -----------------------------------------------------------------------


async def _cancel_all(
    store: InteractionStore | None, cancel: list[str], parked: dict[str, dict[str, Any]]
) -> list[str]:
    """Kill each cancel id's run through the one teardown seam, delivering ``withdrawn``; return the ids acted on.

    A cancel takes the whole run down — every open ask of the run, nested runs and the callers
    waiting on it; nothing of the run is resumed; the cancelled ask's address is free when the
    cancel returns and the rest of the takedown is durable — so a ``start`` after a cancel finds
    the cancelled ask's address free.
    """
    if not cancel or store is None:
        return list(cancel)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        for iid in cancel:
            await kill_park(
                r, store, iid, parked[iid].get("group_id") or "", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN
            )
    return list(cancel)


# --- resume -----------------------------------------------------------------------


async def _drive_resumes(
    store: InteractionStore | None,
    candidates: SubjectCandidates | None,
    resumes: list[ResumeItem],
    parked: dict[str, dict[str, Any]],
    receives_outcome: bool,
    effective_answers: dict[str, Any],
    on_act: Callable[[VisitAct], Awaitable[None]] | None,
) -> Any:
    """Claim each sibling answer and drive it inline through the ONE chokepoint; return the LAST outcome.

    The parallel siblings of one step buffer until the last resolves: each drive but the last returns
    a ``ResumeBuffered``; the last returns the step's terminal (or a re-park). The last drive's return
    is what the visit normalises. ``effective_answers`` maps each resume id to the answer
    ``check_answer`` returned (a FORM's hidden fields dropped), which each drive records and delivers.
    """
    if store is None:
        raise ParkedEntryGoneError("no interactions store is configured")
    result: Any = None
    for item in resumes:
        result = await _resume_one(store, candidates, item, receives_outcome, effective_answers[item.id], on_act)
    return result


async def _resume_one(
    store: InteractionStore,
    candidates: SubjectCandidates | None,
    item: ResumeItem,
    receives_outcome: bool,
    answer: Any,
    on_act: Callable[[VisitAct], Awaitable[None]] | None,
) -> Any:
    """Atomically claim ``item``'s answer and drive its continuation inline through the chokepoint.

    The claim MULTI writes the durable continuation-due record whose ``delivery`` and
    ``run_delivery_id`` are the run's stored values; a lost claim raises
    :class:`ParkedEntryGoneError`. The continuation then runs INLINE, awaited, through
    :func:`drive_and_deliver`, which binds ``resume_origin`` and the park's recorded chain lineage
    (``resume_lineage``) unconditionally and settles delivery by
    ``receives_outcome``. The resumed run writes under the ``continuation`` door with the PARK's
    captured candidates and actor, never under the resumer's door; with a receiver it runs under the
    resumer's turn (:func:`_resumer_context`), one without a receiver under the park's own. A caller
    ask the resumed run raises is judged, with a receiver, by the declaration the resumer stands
    under (a holder's, else its door's), and without one by the park's stored door declaration.
    ``answer`` is the EFFECTIVE
    answer ``check_answer`` returned (a FORM's hidden fields dropped) — recorded and delivered, so
    a resumed run receives the same effective answer every other answer door records. ``on_act``
    hears ``before`` right before the claim call and ``committed`` right after the claim committed.
    The park turn's held writes stay the park's through the drive: :func:`drive_and_deliver` settles
    them once it has cleared the due record, and until then the committed due record re-drives the
    run under the park's own context and that re-drive's landing settles them.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, item.id)
        if state is None:
            raise ParkedEntryGoneError(f"interaction {item.id!r} vanished before its resume claim")
        request = state.request
        response = _caller_response(item.id, answer)
        due_horizon, due_first_attempt_at_ms = continuation_due_timing(interactions_settings())
        if on_act is not None:
            await on_act(VisitAct(action="resume", interaction_ids=(item.id,), phase="before"))
        claimed = await store.record_answer(
            r,
            response,
            state.group_id,
            _reply_ttl(request),
            continuation_horizon=due_horizon,
            continuation_first_attempt_at_ms=due_first_attempt_at_ms,
        )
        if not claimed:
            raise ParkedEntryGoneError(f"interaction {item.id!r} was resolved by another caller before this resume")
        # The answer is this visit's from here on, however its drive ends: record this id on the
        # ambient run record's resumed-interaction list.
        note_resumed_interaction(item.id)
        if on_act is not None:
            await on_act(VisitAct(action="resume", interaction_ids=(item.id,), phase="committed"))
        fingerprint = await store.continuation_fingerprint(r, item.id)

    park_candidates = park_subject_candidates(request) if request.continuation_state_context is not None else candidates
    resumer_landing: AbstractContextManager[None] = (
        declare_holder_caller_ask_landing(current_caller_ask_landing()) if receives_outcome else nullcontext()
    )
    with resumer_landing:
        return await drive_and_deliver(
            store,
            identity=request.continuation_identity or "",
            fingerprint=fingerprint,
            tool=request.continuation_tool or "",
            interaction_id=item.id,
            answer=answer,
            answered_by=response.answered_by,
            # A caller resume is not a medium message: it quotes nothing and carries no params.
            reply_to_medium_message_id=None,
            params=None,
            park_context=request.continuation_state_context,
            resumer_context=_resumer_context(request.continuation_state_context) if receives_outcome else None,
            park_asked_by=request.asked_by,
            caller_ask_landing=request.caller_ask_landing,
            chain_keys=request.chain_keys,
            delivery=request.delivery,
            run_delivery_id=request.run_delivery_id,
            candidates=park_candidates,
            receives_outcome=receives_outcome,
            deferred_binding=request.deferred_binding,
            output_stages=request.deferred_output_stages,
            record_frames=request.record_frames,
            follow_up=request.follow_up,
            session=request.session,
        )


def _resumer_context(park_context: StateContext | None) -> StateContext | None:
    """The state context a resume with a receiver runs under: the park's, under the resumer's turn and inbound.

    The run's reply is the receiver's, so what it holds for that reply is held under the receiver's
    turn; a resumer with no turn leaves the run none.
    """
    if park_context is None:
        return None
    ctx = current_state_context()
    return park_context.model_copy(
        update={
            "turn_id": ctx.turn_id if ctx is not None else None,
            "inbound_id": ctx.inbound_id if ctx is not None else None,
        }
    )


# --- take ------------------------------------------------------------------


async def _take_one(
    store: InteractionStore | None,
    take: TakeItem,
    on_act: Callable[[VisitAct], Awaitable[None]] | None,
) -> Any:
    """Atomically take the waiting outcome; return its result (``failed`` re-raises).

    ``on_act`` hears ``before`` right before the claim call and ``committed`` right after it took
    the outcome.
    """
    if store is None:
        raise ParkedEntryGoneError("no interactions store is configured")
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        if on_act is not None:
            await on_act(VisitAct(action="take", interaction_ids=(take.id,), phase="before"))
        outcome = await store.claim_outcome(r, take.id)
        if outcome is None:
            raise ParkedEntryGoneError(f"interaction {take.id!r} has no waiting outcome to take (already taken)")
        if on_act is not None:
            await on_act(VisitAct(action="take", interaction_ids=(take.id,), phase="committed"))
        # The waiting outcome was atomically claimed (taken): record this id on the
        # ambient run record's resumed-interaction list, then surface a ``failed``
        # outcome to the caller. A miss above raises before recording anything.
        note_resumed_interaction(take.id)
        if outcome.status == "failed":
            raise ParkableRunFailedError(outcome.result)
        return outcome.result


# --- start -----------------------------------------------------------------


async def _run_start(
    target_name: str,
    start: Callable[[Mapping[str, Any]], Awaitable[Any]],
    extras: Mapping[str, Any],
    state_binding: StateBinding | None,
    binding_owner: str | None,
) -> Any:
    """Run ``start(extras)`` under the door's ``state_binding``, deposited ONLY here.

    The binding rides the ambient invoked-tool seam to the dispatch chokepoint, which applies it
    around the started target and never around a resume/take/cancel continuation. ``None`` deposits
    nothing. Token discipline: reset in the ``finally``.
    """
    if state_binding is None:
        return await start(extras)
    token = set_current_tool_invocation(
        ToolInvocation(tool_name=target_name, state_binding=state_binding, binding_owner=binding_owner)
    )
    try:
        return await start(extras)
    finally:
        reset_current_tool_invocation(token)


# --- normalise what came back ----------------------------------------------


async def _normalise(
    store: InteractionStore | None, candidates: SubjectCandidates | None, value: Any, *, answered: str | None = None
) -> tuple[_Kind, Any, list[ParkedEntry], _Wait | None]:
    """Classify a start/resume return into ``(kind, result, asks, suspended)`` PER ASK.

    A ``SuspendedInteraction`` with caller asks → ``asks`` (their full entries); with only user asks
    → ``parked`` (the sentinel). A ``ResumeBuffered`` after the answer to ``answered`` → ``asks`` for any
    question left that is the caller's, else ``parked``, its sentinel over every id left, or the wait
    itself where none is. A ``ResumeHandedOff`` and
    :data:`~tai42_contract.interactions.NO_RUN_RESULT` (a terminal that reached its receiver another
    way, or none) → ``none``; anything else — ``None`` included, a run whose value is null — is the
    final result.
    """
    if isinstance(value, SuspendedInteraction):
        return await _normalise_suspended(store, candidates, value)
    if isinstance(value, ResumeBuffered):
        return await _normalise_buffered(store, candidates, value, answered)
    if isinstance(value, ResumeHandedOff | NoRunResult):
        return "none", None, [], None
    return "result", value, [], None


async def _normalise_suspended(
    store: InteractionStore | None,
    candidates: SubjectCandidates | None,
    sentinel: SuspendedInteraction,
) -> tuple[_Kind, Any, list[ParkedEntry], SuspendedInteraction | None]:
    """A ``SuspendedInteraction`` → ``asks`` for its caller ids, else ``parked`` with the sentinel.

    On the ``asks`` kind the outcome also carries the re-park sentinel over EVERY still-open id of the
    step (its caller subset in ``caller_interaction_ids``), so a caller passing the step up hands the
    sentinel itself back; the user-only ``parked`` kind returns the incoming sentinel unchanged.
    """
    if sentinel.caller_interaction_ids:
        asks = await _entries_for(store, candidates, sentinel.caller_interaction_ids)
        open_sentinel = await _open_step_sentinel(
            store,
            sentinel.interaction_ids,
            sentinel.caller_interaction_ids,
            sentinel.expiry_at,
            reported_owner=sentinel.resume_owner,
        )
        return "asks", None, asks, open_sentinel
    return "parked", None, [], sentinel


async def _normalise_buffered(
    store: InteractionStore | None,
    candidates: SubjectCandidates | None,
    buffered: ResumeBuffered,
    answered: str | None,
) -> tuple[_Kind, Any, list[ParkedEntry], _Wait | None]:
    """A ``ResumeBuffered`` → ``asks`` for the remaining caller ids, else ``parked``.

    Both kinds carry the re-park sentinel over ALL remaining ids, the ``asks`` kind with its caller subset split out,
    under the owner and the deadline the driver reported. The caller's are those asked of it that every run on the way
    from the waiting step hands on (:func:`questions_behind_answer`). With no id remaining the step waits with nothing
    to answer now, and the outcome carries that wait. An id the driver named may be off the parked list: its answer was
    given meanwhile.
    """
    if not buffered.remaining_ids:
        return "parked", None, [], buffered
    behind = None if answered is None else await questions_behind_answer(answered)
    handed = [iid for iid in buffered.remaining_ids if behind is None or iid in behind.handed]
    caller_ids = await caller_questions(handed)
    sentinel = await _open_step_sentinel(
        store,
        buffered.remaining_ids,
        caller_ids,
        buffered.expiry_at,
        reported_owner=buffered.resume_owner,
        nested_ids=() if behind is None else [iid for iid, member in behind.members.items() if iid != member],
    )
    if caller_ids:
        return "asks", None, await _entries_for(store, candidates, caller_ids), sentinel
    return "parked", None, [], sentinel


async def _open_step_sentinel(
    store: InteractionStore | None,
    open_ids: list[str],
    caller_ids: list[str],
    reported_expiry: datetime | None = None,
    *,
    reported_owner: str | None = None,
    nested_ids: Collection[str] = (),
) -> SuspendedInteraction | None:
    """Build the re-park sentinel over the still-open ids of one step (user + caller).

    ``interaction_ids`` is every still-open id. Those in ``nested_ids`` are of runs the step waits for: each
    is resumed by the run that asked it, so its stored owner is none of the step's.
    ``caller_interaction_ids`` is the caller's subset. ``resume_owner`` is the
    owner the run reporting the step named on its own sentinel
    (``reported_owner``), kept unchanged so a holder above it adopts the re-park rather than
    chaining it: in a holder chain the run reporting the step owns the re-park under its OWN resume
    continuation, which is not the continuation the innermost run stored on the open asks. When the
    run named no owner the sentinel falls back to the continuation stored on those interactions,
    which one step shares — and differing stored owners there is a corrupt step and raises rather
    than picking one. ``expiry_at`` is the step's deadline: the latest of every open ask's stored
    ``expiry_at`` and ``reported_expiry`` (the deadline the run's own sentinel reported, which also
    covers an open id the store does not hold, such as a chained key). A caller that parks on, or
    releases, this step bounds that wait by it: the step's terminal comes no later than its last
    open ask's deadline. ``None`` when nothing remains.
    """
    if not open_ids or store is None:
        return None
    owners: set[str] = set()
    deadlines = [reported_expiry] if reported_expiry is not None else []
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        for iid in open_ids:
            state = await store.get_state(r, iid)
            if state is None:
                continue
            if state.request.continuation_tool is not None and iid not in nested_ids:
                owners.add(state.request.continuation_tool)
            if state.request.expiry_at is not None:
                deadlines.append(state.request.expiry_at)
    if reported_owner is not None:
        owner = reported_owner
    else:
        if len(owners) > 1:
            raise RuntimeError(
                f"a suspended step's interactions carry differing resume owners {sorted(owners)}; "
                "one step has one resume owner"
            )
        owner = next(iter(owners), None)
    return SuspendedInteraction(
        interaction_id=open_ids[0],
        interaction_ids=open_ids,
        caller_interaction_ids=list(caller_ids),
        resume_owner=owner,
        expiry_at=max(deadlines) if deadlines else None,
    )


async def _entries_for(
    store: InteractionStore | None, candidates: SubjectCandidates | None, ids: list[str]
) -> list[ParkedEntry]:
    """The full parked entries of ``ids``, read back off the run's own parked list after a park."""
    index = await _parked_index(store, candidates, ids)
    return [ParkedEntry(**index[iid]) for iid in ids if iid in index]


# --- the shared park answer + start normalisation --------------------------------------


def run_answer(outcome: VisitOutcome) -> RunAnswer:
    """The ONE run answer a direct door hands back for a visit outcome, discriminated on ``kind``.

    Wrapped secrets are NOT revealed here — the sync door reveals them on its own ``result`` and
    every recorder masks its own copy. The visit always sets the sentinel on an ``asks``/``parked``
    outcome, so one without it is a defect and raises.
    """
    if outcome.kind == "result":
        return RunResultAnswer(result=outcome.result)
    if outcome.kind == "none":
        return RunNoneAnswer()
    suspended = outcome.suspended
    if suspended is None:
        raise RuntimeError(f"visit outcome of kind {outcome.kind!r} carries no suspended sentinel")
    if outcome.kind == "asks":
        if not isinstance(suspended, SuspendedInteraction):
            raise RuntimeError("visit outcome of kind 'asks' carries no re-park sentinel")
        return RunAsksAnswer(asks=outcome.asks, suspended=suspended)
    return RunParkedAnswer(suspended=suspended)


async def normalise_started(value: Any) -> VisitOutcome:
    """Classify a raw start return into a ``started`` :class:`VisitOutcome` over the ambient subject.

    The same normalisation :func:`visit` applies to what ``start`` returned, exposed for a door
    that already ran its start inside its OWN visit and only needs the return classified into
    caller asks / a re-park / a final result. Resolves the store and ambient subject
    candidates exactly as :func:`visit` does before it starts.
    """
    store = InteractionStore(interactions_settings().key_prefix) if interactions_store_configured() else None
    ctx = current_state_context()
    candidates = ctx.addressed_subjects() if ctx is not None else None
    kind, result, asks, suspended = await _normalise(store, candidates, value)
    return VisitOutcome(action="started", cancelled=[], kind=kind, result=result, asks=asks, suspended=suspended)


# --- small helpers ---------------------------------------------------------------------


def _now() -> datetime:
    """The current UTC time an answered record is stamped with."""
    return datetime.now(UTC)


def _reply_ttl(request: InteractionRequest) -> int:
    """Short reply-key TTL ≈ the remaining timeout budget, so a late claim expires rather than resurrects."""
    remaining = int((request.timeout_at - _now()).total_seconds())
    return max(1, remaining)


__all__ = [
    "CALLER_RESUMED_BY",
    "normalise_started",
    "run_answer",
    "visit",
]
