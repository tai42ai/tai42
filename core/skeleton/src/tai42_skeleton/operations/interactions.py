"""The human answer operation for the ask interactions surface.

``answer_interaction`` is the authenticated human answer door
(``POST /api/interactions/{interaction_id}/answer``): the value is validated
server-side against the stored question's ``answer_format`` before the blocked
caller is woken; an invalid answer is rejected loudly and the caller stays
blocked. An EXTERNAL question is answered through its callback URL, never here;
``read_open_interaction`` and ``answer_open_interaction`` hold the door's gates but
that refusal, for the act that completes an external ask's own surface.

The answer is validated through the shared ``check_answer`` (``tai42_app.interactions.check_answer``
/ :mod:`tai42_skeleton.interactions.answer_check`), the one check every door reaches. The
serializer-guarded claim lives here because the router's still-handler callback door shares it. The
router's HTTP-edge extractor reads/parses the request body (the byte cap → 413, invalid JSON,
neither or both of ``answer`` and ``answer_text`` → 400) and hands this operation the already-parsed
``answer`` value, or the person's typed reply as a :class:`PersonReply`, which the reply reader
reads before the check.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

from pydantic import BaseModel, Field
from tai42_contract.interactions import (
    PARK_COMPLETION_WITHDRAWN,
    AnswerFormat,
    AnswerMismatchError,
    FormReactionClosedError,
    FormReactionHandlerError,
    FormReactionRequestError,
    InteractionRequest,
    InteractionResponse,
    InteractionState,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.form_values import FormValues
from tai42_kit.utils.keyset_paging import page_past

from tai42_skeleton.access_control.user import bound_identity
from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.interactions.answer_check import FormFieldRefusedError, check_answer, read_reply_text
from tai42_skeleton.interactions.caller_ask import CALLER_ASK_RESOLUTION_REFUSED, is_caller_ask
from tai42_skeleton.interactions.continuation_dispatch import continuation_due_timing, fire_continuation_after_claim
from tai42_skeleton.interactions.form_shape_words import row_labels
from tai42_skeleton.interactions.kill import kill_park
from tai42_skeleton.interactions.question_format import stored_question
from tai42_skeleton.interactions.reaction import (
    SubmittedCheckRejectedError,
    enforce_submitted_check,
    react,
)
from tai42_skeleton.interactions.readers import current_reader, refusal
from tai42_skeleton.interactions.settings import (
    interactions_settings,
    interactions_store_configured,
)
from tai42_skeleton.interactions.store import KILL_ACT_ON_PENDING, InteractionStore, UnreadableQuestion, ttl
from tai42_skeleton.interactions.store.address import AskAddress
from tai42_skeleton.interactions.store.pending_order import PendingPosition
from tai42_skeleton.interactions.withdrawal import (
    cancel_session_ask,
    lost_claim_refusal,
    withdrawn_mark_refusal,
    withdrawn_refusal,
)
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PayloadTooLargeError,
    UpstreamError,
    operation,
)
from tai42_skeleton.operations._paging import page_limit, read_cursor
from tai42_skeleton.operations.response_models.interactions import (
    InteractionActionResult,
    InteractionWindow,
    PendingInteractionListing,
    UnreadableInteraction,
)
from tai42_skeleton.utils.finite_json import UnstorableJsonError


class InteractionAnswer(BaseModel):
    """An answer to a pending interaction: exactly one of ``answer`` and ``answer_text``.

    ``answer`` is a value, taken as given; ``answer_text`` is a person's typed reply, read by the
    reply reader (a ``free`` ask's by its own ``schema``, a ``text`` ask's as given). Either is then
    validated at runtime against the interaction's own answer schema.
    """

    answer: Any = None
    answer_text: str | None = None


@dataclass(frozen=True)
class PersonReply:
    """A person's typed reply to an ask, read by the reply reader before the answer check."""

    text: str


class InteractionReact(BaseModel):
    """A mid-form reaction to an OPEN reacting form.

    ``event`` is the triggering event (``{"kind", "field"?|"page"?}``) and ``values`` the
    partial values filled so far; both are validated at runtime against the stored reacting
    form (its declared triggers and schema).
    """

    event: dict[str, Any]
    values: dict[str, Any]


class InteractionReactionResult(BaseModel):
    """The in-app reaction door's result: the ``interaction_id`` and the validated form ``update``."""

    interaction_id: str
    update: dict[str, Any]


async def _claim_storable_answer(
    store: InteractionStore,
    r: Any,
    response: InteractionResponse,
    group_id: str,
    reply_ttl: int,
    *,
    ticket: str | None = None,
    ticket_ttl: int | None = None,
    continuation_horizon: int | None = None,
    continuation_first_attempt_at_ms: int | None = None,
) -> bool:
    """Call ``record_answer`` and return its claim result; an answer the store cannot hold is a 400.

    An answer the store cannot hold and read back (a value nested too deep, or a non-finite number)
    raises ``UnstorableJsonError`` at the top of ``record_answer``, before any Redis write, so nothing
    is left half-written; here it is a :class:`BadRequestError` of the same text.

    ``continuation_horizon`` / ``continuation_first_attempt_at_ms`` are threaded to
    ``record_answer`` so an async park's durable continuation-due record is enqueued
    ATOMICALLY with the claim; a sync question passes ``None`` and enqueues nothing.
    """
    try:
        return await store.record_answer(
            r,
            response,
            group_id,
            reply_ttl,
            ticket=ticket,
            ticket_ttl=ticket_ttl,
            continuation_horizon=continuation_horizon,
            continuation_first_attempt_at_ms=continuation_first_attempt_at_ms,
        )
    except UnstorableJsonError as exc:
        raise BadRequestError(str(exc)) from exc


async def _let_the_run_go_on(
    store: InteractionStore, r: Any, request: InteractionRequest, response: InteractionResponse
) -> None:
    """End the channel's hold on the question ``response`` just answered, then fire its run's continuation.

    In that order, so the run's next question finds the conversation free. The run of a sync question goes on
    as soon as its answer is recorded, so the ask that waits for the answer ends the hold itself.
    """
    if request.mode != "async":
        return
    await complete_owed_settle(r, store, request.interaction_id)
    await fire_continuation_after_claim(r, store, request, response)


async def _held_state(store: InteractionStore, r: Any, interaction_id: str) -> InteractionState:
    """The state of ``interaction_id``; where none is held, the refusal of :func:`_refuse_unheld`."""
    state = await store.get_state(r, interaction_id)
    if state is None:
        await _refuse_unheld(store, r, interaction_id)
    return state


async def _refuse_unheld(store: InteractionStore, r: Any, interaction_id: str) -> NoReturn:
    """Refuse an act on an ask no state is held of: a 409 naming the cause its withdrawn mark holds, else a 404."""
    withdrawn = await withdrawn_mark_refusal(r, store, interaction_id)
    if withdrawn is not None:
        raise ConflictError(withdrawn)
    raise NotFoundError("Interaction not found")


async def _held_person_ask(store: InteractionStore, r: Any, interaction_id: str) -> InteractionState:
    """The held state of ``interaction_id``; a caller ask, addressed to the calling run, is a 409."""
    state = await _held_state(store, r, interaction_id)
    if is_caller_ask(state):
        # A caller ask is addressed to the calling run and resolved only by that run
        # resuming; the human answer door never answers it.
        raise ConflictError(CALLER_ASK_RESOLUTION_REFUSED)
    return state


def _refuse_ended(state: InteractionState) -> InteractionState:
    """``state``, or a 409 where it is already answered or withdrawn."""
    if state.status == "answered":
        raise ConflictError("Interaction already answered")
    withdrawn = withdrawn_refusal(state.request.interaction_id, state)
    if withdrawn is not None:
        raise ConflictError(withdrawn)
    return state


async def _load_answerable_state(store: InteractionStore, r: Any, interaction_id: str) -> InteractionState:
    """Read the interaction state and run the pre-audience guards.

    A missing state is a 404, or a 409 naming the cause where the ask's withdrawn mark stands, an EXTERNAL question a
    400 (answered via its callback URL), an already-answered or withdrawn question a 409. Returns the answerable state.
    """
    state = await _held_person_ask(store, r, interaction_id)
    if state.request.answer_format is AnswerFormat.EXTERNAL:
        raise BadRequestError("external interactions are answered via their callback URL")
    return _refuse_ended(state)


async def _load_open_state(store: InteractionStore, r: Any, interaction_id: str) -> InteractionState:
    """The pre-audience guards of :func:`_load_answerable_state` but its refusal of an EXTERNAL question."""
    return _refuse_ended(await _held_person_ask(store, r, interaction_id))


def _mismatch_text(exc: AnswerMismatchError, request: InteractionRequest) -> str:
    """The 400 text for a refused answer: a FORM field's plain sentence led by that field's label.

    This door's error carries one message, so a FORM refusal that names its field reads
    ``"Label: sentence"``, the label the ``title`` of the field itself, at any depth, else its name, after the
    rows it stands in — the person can tell which field failed and how. Any other refusal reads as the answer
    check worded it.
    """
    message = str(exc)
    payload = request.format_payload or {}
    schema = payload.get("schema")
    if request.answer_format is not AnswerFormat.FORM or exc.field is None or not isinstance(schema, dict):
        return message
    if not isinstance(exc, FormFieldRefusedError):
        return f"{exc.field}: {message}"
    named = [step for step in exc.place if isinstance(step, str)]
    title = FormValues(schema, lambda node: "title" in node).label(exc.answer, exc.place)
    label = ", ".join([*row_labels(exc.place, payload.get("wording")), title or named[-1]])
    return f"{label}: {message}"


def _authorize_actor(address: AskAddress) -> str:
    """The ask's gate on a door that acts on it: the acting caller's id, or a loud ``403`` naming whom it is for.

    Only a caller who reads the ask (:class:`~tai42_skeleton.interactions.readers.AskReader`) acts
    on it; the id returned is the one an answer records as its ``answered_by``.
    """
    identity = bound_identity()
    if identity is None or identity.user_id is None or not current_reader().reads(address):
        raise ForbiddenError(refusal(address))
    return identity.user_id


@operation(
    name="answer_interaction",
    summary="Answer a pending interaction",
    tags=["interactions"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, PayloadTooLargeError, UpstreamError],
    request_model=InteractionAnswer,
    response_model=InteractionActionResult,
)
async def answer_interaction(interaction_id: str, answer: Any) -> dict:
    """Answer a pending interaction through the authenticated human door.

    A value is checked as given; a person's typed reply (the body's ``answer_text``) is read by the
    reply reader first.

    The ask's gate (after the existence/format/status guards): only a caller who reads the ask
    (:class:`~tai42_skeleton.interactions.readers.AskReader`) answers it; every other caller is a
    loud ``403``. This gate is sound ONLY because a caller can never obtain a question's callback
    ticket — the ticket is delivered exclusively over the configured channel (never on any
    read/stream frame), so the unauthenticated callback route stays the sole ticket-bearing
    surface and no filtered stream leaks it.
    """
    # A person's typed reply to an EXTERNAL question meets the reply reader's refusal of its format.
    load_state = _load_open_state if isinstance(answer, PersonReply) else _load_answerable_state
    return await _answer(interaction_id, answer, load_state)


#: How a door reads the state it answers: the gates it holds before the audience check.
_StateLoader = Callable[[InteractionStore, Any, str], Awaitable[InteractionState]]


async def _answer(interaction_id: str, answer: Any, load_state: _StateLoader) -> dict:
    """Answer ``interaction_id`` with ``answer`` on the state ``load_state`` reads, through the door's one claim."""
    # OFF gate: with no store configured no interaction can exist — a 404
    # byte-identical to the genuine miss below, so the door is no oracle.
    if not interactions_store_configured():
        raise NotFoundError("Interaction not found")
    store = InteractionStore(interactions_settings().key_prefix)

    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await load_state(store, r, interaction_id)
        await _record_answer(store, r, state, answer)

    return {"interaction_id": interaction_id, "status": "answered"}


async def _record_answer(store: InteractionStore, r: Any, state: InteractionState, answer: Any) -> None:
    """Check ``answer`` against the ask ``state`` holds, claim it for the caller, and wake what waits on it."""
    interaction_id = state.request.interaction_id
    answered_by = _authorize_actor(AskAddress.of_request(state.request))
    question = stored_question(state.request)
    try:
        if isinstance(answer, PersonReply):
            answer = read_reply_text(question, answer.text)
        # ``check_answer`` returns the answer the consumer receives — identical to the
        # input but for a FORM, whose conditionally-hidden fields are dropped here once
        # (the single facet), so every answer door records the same effective answer.
        answer = check_answer(question, answer)
    except AnswerMismatchError as exc:
        raise BadRequestError(_mismatch_text(exc, state.request)) from exc
    # The consumer's submit check is enforced HERE, by the server, before anything records:
    # a reacting form that declares ``submitted`` runs its handler through the one reaction
    # chokepoint with the effective answer. A clean run proceeds; per-field errors refuse the
    # answer (the form stays open); a handler raise/timeout refuses loudly. A client that ran
    # the check first is only an early-error optimisation — the server never skips it.
    try:
        await enforce_submitted_check(interaction_id, state.request.answer_format, state.request.format_payload, answer)
    except SubmittedCheckRejectedError as exc:
        raise BadRequestError(exc.reason) from exc
    except FormReactionClosedError as exc:
        raise ConflictError(exc.reason) from exc
    except FormReactionHandlerError as exc:
        raise UpstreamError(exc.reason) from exc
    response = InteractionResponse(
        interaction_id=interaction_id,
        answer=answer,
        answered_by=answered_by,
        answered_at=datetime.now(UTC),
    )
    # An async park enqueues its durable continuation-due record atomically with
    # the claim; a sync question passes no timing and enqueues nothing.
    due_horizon, due_first_attempt_at_ms = (
        continuation_due_timing(interactions_settings()) if state.request.mode == "async" else (None, None)
    )
    claimed = await _claim_storable_answer(
        store,
        r,
        response,
        state.group_id,
        ttl.reply_ttl(state.request, interactions_settings().blocking_grace_seconds),
        continuation_horizon=due_horizon,
        continuation_first_attempt_at_ms=due_first_attempt_at_ms,
    )
    if not claimed:
        await _refuse_lost_claim(store, r, interaction_id)
    # Only the door that claimed the answer comes here, so the run goes on once.
    await _let_the_run_go_on(store, r, state.request, response)


async def read_open_interaction(interaction_id: str) -> InteractionRequest:
    """The ask ``interaction_id`` as the answer door's gates read it, all but its ``external`` refusal; answers nothing.

    The door's refusals hold: ``404`` for an id the machinery holds nothing of, ``403`` for a caller
    the ask is not addressed to, ``409`` for an ask answered or withdrawn. Its caller completes an
    ``external`` ask's own surface, which the door's route and tool face refuse.
    """
    if not interactions_store_configured():
        raise NotFoundError("Interaction not found")
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await _load_open_state(store, r, interaction_id)
    _authorize_actor(AskAddress.of_request(state.request))
    return state.request


async def answer_open_interaction(interaction_id: str, answer: Any) -> dict:
    """Answer ``interaction_id`` as :func:`answer_interaction` does, all but its ``external`` refusal.

    Its caller completes an ``external`` ask's own surface, under the identity the ask is addressed to.
    """
    return await _answer(interaction_id, answer, _load_open_state)


@operation(
    name="react_interaction",
    summary="React to an open form interaction",
    tags=["interactions"],
    destructive=False,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, PayloadTooLargeError, UpstreamError],
    request_model=InteractionReact,
    response_model=InteractionReactionResult,
)
async def react_interaction(interaction_id: str, event: dict, values: dict) -> dict:
    """React to an OPEN reacting form through the AUTHENTICATED in-app door — the ``channel=None`` surface.

    The SIBLING of the authenticated answer door, under the SAME authenticated correlation:
    the same existence/format/status guards and the SAME gate (only a caller who reads the ask
    reacts to it). It then runs the ONE ``react``
    chokepoint, which asserts the form is open, type-validates the partial values, runs the
    asker's handler under its stored identity with a deadline, validates the returned update,
    and returns it. STATELESS: no answer is recorded, the interaction is never resolved, the
    stored request is never rewritten. A closed form is a ``409``, a malformed request a
    ``400``, and a handler that raises or times out a loud ``502`` (never a stale value).
    """
    # OFF gate: with no store configured no interaction can exist — a 404 byte-identical to
    # the genuine miss, mirroring the answer door.
    if not interactions_store_configured():
        raise NotFoundError("Interaction not found")
    store = InteractionStore(interactions_settings().key_prefix)

    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        # The answer door's exact correlation — existence/format/status + the gate —
        # applied before the reaction runs, inheriting it, adding nothing.
        state = await _load_answerable_state(store, r, interaction_id)
        _authorize_actor(AskAddress.of_request(state.request))
    try:
        update = await react(interaction_id, event, values, log_invalid_update=True)
    except FormReactionClosedError as exc:
        raise ConflictError(exc.reason) from exc
    except FormReactionRequestError as exc:
        raise BadRequestError(exc.reason) from exc
    except FormReactionHandlerError as exc:
        raise UpstreamError(exc.reason) from exc
    return {"interaction_id": interaction_id, "update": update}


@operation(
    name="cancel_interaction",
    summary="Cancel a pending interaction",
    tags=["interactions"],
    destructive=True,
    errors=[ConflictError, ForbiddenError, NotFoundError],
    response_model=InteractionActionResult,
)
async def cancel_interaction(interaction_id: str) -> dict:
    """Cancel a pending interaction — WITHDRAW one specific ask without answering or deleting its thread.

    The mirror of ``answer_interaction`` for the terminal-without-an-answer case: it
    takes the pending question's whole run down through the status-gated kill seam
    (``kill_park``) — every open ask of the run, nested runs and the callers waiting on it —
    so NO continuation fires — nothing of the run is resumed — and the removed event
    rides tagged ``reason="cancelled"`` so a live operator surface tells a deliberate
    withdrawal apart from a timeout/expiry removal. A door that started the run is delivered
    the ``withdrawn`` terminal: nothing is said to the person.

    A session's ask is no run chain: its cancel withdraws it — the ask leaves every inbox — and
    fires its stored continuation with the cancel provenance, so its session hands the withdrawal
    on; a later answer, and a cancel of an ask already withdrawn, meet ``409 ask <id> was withdrawn
    (<cause>)``.

    Status-gated exactly like the answer door, by what the store still holds for the id: a
    PENDING (or parked) question cancels; a held ``answered`` question is a loud ``409``
    conflict; a session's ask held ``withdrawn`` meets the withdrawal's ``409`` above — a re-cancel
    among them — and so, until the ask's expiry, does an id with no state whose withdrawn mark
    stands: a session's ask withdrawn before it was persisted, and a question of a paused run
    that a later call on its thread took down. Any other id with no state is a ``404``,
    whatever ended it, as at the answer door; so the teardown re-run on a cancelled run
    chain's ask is a clean no-op, and its re-cancel reports the question gone rather than
    double-tearing anything down. It is a TEARDOWN door, so unlike the user-facing answer door it
    accepts a CALLER ask (``to="caller"``) as well as a user ask, and unlike the answer door it is
    answer-format-AGNOSTIC: an EXTERNAL ask is a pending ask an operator may withdraw, so it is
    cancellable too.

    The teardown ends the question and, for a question delivered over a channel before its
    deadline, owes that channel one settle, completed as this door returns where the channel is
    reachable and behind the door otherwise; the rest of the run's takedown is durable and
    finishes behind the door. The question already sent stays on the medium: a
    participant who still answers it reaches the callback door, which answers a question whose
    state is gone with a ``404`` and a withdrawn one with the withdrawal's ``409``; the inbound
    ladder maps either to a fresh bridged turn.

    The gate is ``answer_interaction``'s (after the existence/status guards): only a caller who
    reads the ask cancels it; every other caller is a loud ``403``.
    """
    # OFF gate: with no store configured no interaction can exist — a 404 byte-identical
    # to the genuine miss below, so the door is no oracle (mirrors the answer door).
    if not interactions_store_configured():
        raise NotFoundError("Interaction not found")
    store = InteractionStore(interactions_settings().key_prefix)

    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        # Read without the question, so one that cannot be read is withdrawn like any other.
        head = await store.ask_head(r, interaction_id)
        if head is None:
            await _refuse_unheld(store, r, interaction_id)
        if head.status == "answered":
            raise ConflictError("Interaction already answered")
        withdrawn = withdrawn_refusal(interaction_id, head)
        if withdrawn is not None:
            raise ConflictError(withdrawn)
        _authorize_actor(head.address)
        if head.session is not None:
            # A session's ask is withdrawn and its session told, never torn down as a run chain.
            if not await cancel_session_ask(r, store, interaction_id, head.group_id):
                await _refuse_lost_claim(store, r, interaction_id)
            return {"interaction_id": interaction_id, "status": "cancelled"}
        # Status-gated teardown routed through the kill seam on the single-park precondition
        # (``KILL_ACT_ON_PENDING``): it fires NO continuation, tags the removed event ``cancelled``
        # and delivers the run's ``withdrawn`` terminal. An answer that committed between the read
        # and the atomic claim leaves the park to its own continuation — the kill writes nothing and
        # surfaces as ``"answered"`` here (a loud 409 conflict, no teardown, no terminal); a state
        # that vanished between the read and the teardown surfaces as ``"gone"`` (refused as the
        # answer door refuses an interaction no state is held of).
        result = await kill_park(
            r,
            store,
            interaction_id,
            head.group_id,
            reason="cancelled",
            act_on=KILL_ACT_ON_PENDING,
            terminal=PARK_COMPLETION_WITHDRAWN,
        )
        if result == "answered":
            raise ConflictError("Interaction already answered")
        if result == "gone":
            await _refuse_unheld(store, r, interaction_id)

    return {"interaction_id": interaction_id, "status": "cancelled"}


async def _refuse_lost_claim(store: InteractionStore, r: Any, interaction_id: str) -> NoReturn:
    """Refuse an act whose ask was resolved between its read and its claim, as the door refuses an ended ask."""
    try:
        withdrawn = await lost_claim_refusal(r, store, interaction_id)
    except LookupError:
        await _refuse_unheld(store, r, interaction_id)
    raise ConflictError(withdrawn if withdrawn is not None else "Interaction already answered")


def pending_frame(request: InteractionRequest) -> dict:
    """The pending frame: the client shape of one pending question, every reader of a pending ask's."""
    # A verifier config rides ``format_payload`` server-side; STRIP it from the
    # client frame (the browser never needs the verifier name / secret_env) and
    # in its place emit ``server_verified`` so the UI renders a non-actionable
    # "awaiting a verified server callback" card instead of a dead confirm link.
    format_payload = request.format_payload
    server_verified = False
    if format_payload is not None and "verifier" in format_payload:
        format_payload = {k: v for k, v in format_payload.items() if k != "verifier"}
        server_verified = True

    data = {
        "interaction_id": request.interaction_id,
        "group_id": request.group_id,
        "question": request.question,
        "answer_format": request.answer_format.value,
        "format_payload": format_payload,
        "created_at": request.created_at.isoformat(),
        "timeout_at": request.timeout_at.isoformat(),
        # Rides every add frame (list door + live tail) so the UI can label the
        # answered state of a sensitive question, whose body is never persisted.
        "sensitive": request.sensitive,
    }
    if server_verified:
        data["server_verified"] = True
    if request.channel is not None:
        data["channel"] = request.channel
    # The zone an answer's clock time without an offset is read in.
    if request.time_zone is not None:
        data["time_zone"] = request.time_zone
    # Attribution, additive and absent-when-None (the channel/media idiom). The
    # feed is the channel operator's own authed surface already scoped by the
    # audience read-gate, so ``recipient`` (a delivery address) rides as-is,
    # unmasked. ``recipient``/``origin`` are display/binding-only; ``audience`` IS
    # the isolation axis, emitted here purely for display — the feed is already
    # audience-gated at the read query, so echoing it grants no extra reach.
    if request.recipient is not None:
        data["recipient"] = request.recipient
    if request.origin is not None:
        data["origin"] = request.origin
    if request.audience is not None:
        data["audience"] = request.audience
    # Display-only media rides the add frame as plain JSON dicts when present
    # (absent — no key — when the question has none); ``exclude_none`` keeps a
    # caption-less item lean, and the client treats a missing caption as absent.
    if request.media is not None:
        data["media"] = [item.model_dump(mode="json", exclude_none=True) for item in request.media]
    # A structured ask's payload is its question, carried whole beside ``question``.
    if request.payload is not None:
        data["payload"] = request.payload
    return data


def _unreadable_view(question: UnreadableQuestion) -> dict:
    """An unreadable question as the lists name it."""
    return UnreadableInteraction(
        interaction_id=question.interaction_id, group_id=question.group_id, error=question.error
    ).model_dump(mode="json")


#: The largest page the pending-list door serves. A larger ``page_size`` is capped to it —
#: valid data, not an error — so one read can never ask for an unbounded slice.
MAX_INTERACTIONS_PAGE_SIZE = 200

#: The page the pending-list door serves when a caller names no ``page_size``.
DEFAULT_INTERACTIONS_PAGE_SIZE = 50


class InteractionWindowQuery(BaseModel):
    """The ``?cursor=``/``?page_size=`` window the pending-list door takes.

    Spec metadata only — the door parses its query at the HTTP edge.
    """

    cursor: str | None = Field(default=None, description="The next_cursor of a prior page; the first page has none.")
    page_size: int = Field(
        default=DEFAULT_INTERACTIONS_PAGE_SIZE,
        ge=1,
        description=f"Items per page. A larger value is capped to {MAX_INTERACTIONS_PAGE_SIZE}, never refused.",
    )


@operation(
    name="list_interactions",
    summary="List pending interactions",
    tags=["interactions"],
    errors=[BadRequestError],
    request_model=InteractionWindowQuery,
    response_model=InteractionWindow,
)
async def list_interactions(cursor: str | None = None, page_size: int = DEFAULT_INTERACTIONS_PAGE_SIZE) -> dict:
    """The pending questions the inbox shows, one page at a time.

    The initial-load surface a client reads BEFORE applying the live stream
    (``GET /api/interactions/stream``).

    Order is the store's pending order (the ``created_at`` of the question that made each group
    pending, then stream order within a group). A caller sees only the questions it reads
    (:class:`~tai42_skeleton.interactions.readers.AskReader`) — the filter runs BEFORE paging so
    ``total`` is honest. A ``page_size`` below 1, or a ``cursor`` no page returned, is a 400; a
    ``page_size`` above the cap is capped, never refused. A page continues after the cursor's
    place, so a question answered or added ahead of it moves no later page. The pending read
    reconciles phantom/abandoned questions as it goes (phantom-group prune, abandoned
    past-deadline prune, answered/missing skip). Returns
    ``{"items", "total", "page_size", "next_cursor", "truncated", "unreadable"}`` — ``items``
    carry the same shape as the stream's add frames, ``next_cursor`` is ``None`` on the last
    page, ``truncated`` is always ``false`` (the pending index is the whole set, sliced in
    memory), and ``unreadable`` names, on every page, each pending question that cannot be read and
    why: it is in neither the items nor the total, and cancelling its id ends it.
    """
    limit = page_limit(page_size, max_page_size=MAX_INTERACTIONS_PAGE_SIZE)
    after = read_cursor(cursor, PendingPosition.from_token)
    # OFF gate: with no store configured nothing is pending — the honest empty page
    # (the malformed-window 400 above still applies, so the door is no configured oracle).
    if not interactions_store_configured():
        return {"items": [], "total": 0, "page_size": limit, "next_cursor": None, "truncated": False, "unreadable": []}
    store = InteractionStore(interactions_settings().key_prefix)
    reader = current_reader()
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        pending, unreadable = await store.pending(r)
    # Filtered BEFORE paging so the total counts what the caller may actually see.
    pending = [question for question in pending if reader.reads(AskAddress.of_request(question.request))]
    window, following = page_past(
        [(question.position, question.request) for question in pending],
        limit,
        None if after is None else lambda position: position.follows(after),
    )
    return {
        "items": [pending_frame(request) for request in window],
        "total": len(pending),
        "page_size": limit,
        "next_cursor": following.to_token() if following is not None else None,
        "truncated": False,
        "unreadable": [_unreadable_view(question) for question in unreadable if reader.reads(question.address)],
    }


#: The largest ``?limit=`` the parked-interactions audit door serves. A larger value is
#: clamped to it (valid data, not an error), so one audit can never ask for an unbounded slice.
MAX_PENDING_INTERACTIONS_LIMIT = 1000

#: The parked-interactions audit door's default slice when a caller names no ``?limit=``.
DEFAULT_PENDING_INTERACTIONS_LIMIT = 500


class PendingInteractionsQuery(BaseModel):
    """The ``?limit=`` window the parked-interactions audit door takes.

    Spec metadata only — the door parses its query at the HTTP edge, and the operation
    clamps the value to ``1..``:data:`MAX_PENDING_INTERACTIONS_LIMIT`.
    """

    limit: int = Field(
        default=DEFAULT_PENDING_INTERACTIONS_LIMIT,
        description=(
            f"Max parked asks to return, soonest-expiry first. Bounded to "
            f"1..{MAX_PENDING_INTERACTIONS_LIMIT}; an out-of-range value is clamped, never refused."
        ),
    )


@operation(
    name="list_pending_interactions",
    summary="List parked (async) interactions awaiting an answer",
    tags=["interactions"],
    errors=[BadRequestError],
    request_model=PendingInteractionsQuery,
    response_model=PendingInteractionListing,
)
async def list_pending_interactions(limit: int = DEFAULT_PENDING_INTERACTIONS_LIMIT) -> dict:
    """A read-only admin audit of the parked async asks awaiting an answer.

    The native surface a scheduled watchdog tool reads to spot parks nearing (or past) their
    expiry.

    A caller sees only the parks it reads, the inbox's own rule
    (:class:`~tai42_skeleton.interactions.readers.AskReader`) — never a 403: this operation is
    projected, and a projected route must agree with the gate for every identity it is projected
    to (the owned-keys e2e pins that invariant).
    Reads the ``pending:expiry`` index WITHOUT mutating it (no claim, no TTL change):
    purely an audit. ``limit`` is clamped to ``1..``:data:`MAX_PENDING_INTERACTIONS_LIMIT`
    (default :data:`DEFAULT_PENDING_INTERACTIONS_LIMIT`); it bounds the underlying index
    scan, so a caller's filtered slice may hold fewer items. Returns
    ``{"items", "count", "unreadable"}`` — each item carries ``interaction_id``, ``group_id``,
    ``question`` (truncated), ``channel``, ``recipient``, ``audience``, ``thread_id``
    (when the park carries one), ``expiry_at``, ``created_at``, ``mode``; ``unreadable`` names each
    scanned park that cannot be read and why: it is no item, and cancelling its id ends it.
    """
    reader = current_reader()
    limit = min(max(limit, 1), MAX_PENDING_INTERACTIONS_LIMIT)
    # OFF gate: with no store configured no park can exist — the honest empty audit.
    if not interactions_store_configured():
        return {"items": [], "count": 0, "unreadable": []}
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        items, unreadable = await store.list_pending(r, now=datetime.now(UTC), limit=limit, readable=reader.reads)
    return {
        "items": items,
        "count": len(items),
        "unreadable": [_unreadable_view(question) for question in unreadable],
    }
