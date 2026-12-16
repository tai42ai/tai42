"""Dispatch one tool turn to its resolved outcome.

The inbound payload maps to the tool kwargs, the tool runs under the bound execution
identity with the generic tool-route completion bound, and the raw result maps to the
reply (or to a silent/error outcome).
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from typing import TYPE_CHECKING, Any, Literal, cast

from tai42_contract.app import tai42_app
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import AnswerPart, ConversationRoute, HandOverReceipt, Person, TurnSupersededError
from tai42_contract.interactions import (
    LocationElement,
    MediaItem,
    RunTerminalFailed,
    VisitOutcome,
    declare_caller_ask_landing,
    reset_park_completion,
    set_park_completion,
)
from tai42_contract.states.binding import StateBinding
from tai42_contract.tools import tool_call_frame
from tai42_kit.interactions.door_contract import DOOR_START_DEFAULT, evaluate_door_contract, parked_entries_for_jq
from tai42_kit.utils.data import run_jq_bounded

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.target_validators import caller_ask_landing_for_tool_route
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.dispatch import _VisitActs
from tai42_skeleton.conversations.turn.model_call import (
    ModelCallInputError,
    model_call_face,
    model_call_hand_over,
    model_call_start,
    owned_arguments,
)
from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _ResolvedOutcome,
    _SilentOutcome,
    _SupersededOutcome,
    _terminal_failure,
    _text_part,
    _tool_error,
    _ToolOutcome,
)
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn.route_identity import bind_route_turn
from tai42_skeleton.conversations.turn.tool_result import _result_shape
from tai42_skeleton.interactions.parked_runs import list_parked
from tai42_skeleton.interactions.visit import visit
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.tools.door_run import door_arguments

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from tai42_contract.interactions import VisitAct
    from tai42_kit.interactions.door_contract import DoorContractOutcome

    from tai42_skeleton.conversations.models import TargetAction
    from tai42_skeleton.conversations.turn.overlap import Batch
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

logger = logging.getLogger("tai42_skeleton.conversations.turn")


async def _drive_visit(
    route: ConversationRoute,
    thread_id: str,
    *,
    message_id: str,
    inbound_kind: Literal["message", "event"],
    contract: DoorContractOutcome,
    kwargs: dict[str, object],
    start_requested: bool,
    route_state_binding: StateBinding | None,
    owned: Mapping[str, object],
    on_act: Callable[[VisitAct], Awaitable[None]],
) -> VisitOutcome:
    """Drive the route's parkable run through the shared visit and return its :class:`VisitOutcome`.

    Run under the turn's bound execution identity (its ``run_tool`` seam authorizes the
    dispatch and it is the run's fire authority a detached resume re-binds) and the bound generic
    tool-route completion, under which the outermost minting call frame reads that completion as this
    run's out-of-band delivery address. ``visit`` deposits the route's ``state_binding`` around
    ``start`` alone — never around a resume/take/cancel continuation; ``owned``, the arguments the route
    owns on the start, are written over its input after that binding's injections. ``on_act`` hears the
    visit's acts. The caller owns the denied/failed dispatch guards.
    """
    # ``completion_delivery`` imports this module, so the constant is read lazily to keep
    # the door↔turn package free of an import cycle.
    from tai42_skeleton.conversations.turn.completion_delivery import DELIVER_TOOL_COMPLETION_NAME

    # Bind the generic tool-route completion for the turn: a parking tool captures it, and its
    # resumer fires the deferred outcome back to THIS thread out of band. A non-parking tool
    # never reads it. Pin the ORIGINATING route, this turn's ``message_id`` (the late-path
    # deliverer rebuilds ``$turn`` from that stored record), who sent the turn
    # (``inbound_kind``, which decides whether a failure owes the participant a line) and the
    # tool it runs (``target_name``, the minted outcome's target); the thread is the turn's door
    # context's. A linked person may write from a different route before the resume, and the
    # completion must map the outcome through THIS route's reply_expr, not the route the
    # thread's newest record names. Reset in a finally so it never leaks past the turn.
    completion_token = set_park_completion(
        DELIVER_TOOL_COMPLETION_NAME,
        {
            "route_name": route.route_name,
            "message_id": message_id,
            "inbound_kind": inbound_kind,
            "target_name": route.target_name,
        },
    )

    # ``offload_sync``: a synchronous tool runs off the event loop, matching the meta-executor
    # door, so a blocking tool cannot starve the turn engine. ``start`` is ``None`` when the
    # contract asked to start nothing (a ``start_expr`` yielding null).
    async def _start(extras: Mapping[str, Any]) -> object:
        with door_arguments(owned):
            return await accessors._tools().run_tool(route.target_name, kwargs, offload_sync=True, extras=extras)

    try:
        # The outermost minting call frame in its DOOR form (name=None): it mints the run's
        # delivery id and reads the bound completion as its out-of-band address (so a park
        # captures the route's real address, never None) and pushes no chain entry, for a start
        # AND a resume turn alike. The declared caller-ask landing wraps the dispatch so a caller
        # ask an AGENT the run resolves (a direct agent run tool, or one beneath a preset) is
        # judged by THIS route's reply/resume fact — the run-tool face's fail-fast reads the same
        # fact. A plain or composed tool target makes NO claim (``None``): it binds its own resume
        # continuation and delivers back through the park-completion binding, so a missing
        # ``resume_expr`` must not refuse its legitimate caller-ask park — matching the create-time
        # bind check, which governs only an agent target.
        with tool_call_frame(), declare_caller_ask_landing(await caller_ask_landing_for_tool_route(route)):
            return await visit(
                target_name=route.target_name,
                cancel=contract.cancel,
                resume=contract.resume,
                start=_start if start_requested else None,
                extras=contract.extras,
                state_binding=route_state_binding,
                receives_outcome=True,
                on_act=on_act,
            )
    finally:
        reset_park_completion(completion_token)


async def mapped_reply(
    route: ConversationRoute,
    result: object,
    *,
    turn: dict[str, object] | None,
    asks: list[dict[str, Any]],
    parked: list[dict[str, Any]],
) -> _SilentOutcome | _ResolvedOutcome | _FailedOutcome:
    """The outcome a run's ``result`` (or its caller ``asks``) maps to through the route's reply.

    The reply (:func:`_tool_reply`) is an answer, or a silent outcome when it is null or blank. A
    reply the route cannot map is the turn's error outcome (:func:`_reply_failure`), logged with the
    value-free shape of ``result`` (:func:`~tai42_skeleton.conversations.turn.tool_result._result_shape`):
    the structure the run returned is the ground truth of a mapping fault, never its content values.
    """
    try:
        parts = _reply_parts(await _tool_reply(route, result, turn=turn, asks=asks, parked=parked))
    except Exception as exc:
        logger.exception("conversations: mapping the run's reply for route %r failed", route.route_name, exc_info=exc)
        try:
            logger.exception(
                "conversations: the run's result that failed to map for route %r had shape: %s",
                route.route_name,
                _result_shape(result),
            )
        except Exception:
            logger.exception("conversations: result-shape diagnostic failed")
        return _tool_error(_reply_failure(exc))
    if parts is None:
        return _SilentOutcome()
    return _ResolvedOutcome(parts=parts)


async def _tool_outcome_of_result(
    route: ConversationRoute, result: object, *, turn: dict[str, object], parked: list[dict[str, Any]]
) -> _ToolOutcome:
    """Map a started tool run's final result to an outcome.

    A ``kind="result"`` run returned a value, so it is a SUCCESS: it maps through ``reply_expr``
    (:func:`mapped_reply`) with NO status inspection. A failure RAISED a
    :class:`~tai42_contract.interactions.RunTerminalFailed`, caught by the caller before it reaches
    here; a still-parked run is a typed contract value the visit normalised to a caller-ask / re-park
    / silent outcome, never a ``result``.
    """
    return await mapped_reply(route, result, turn=turn, asks=[], parked=parked)


def _reply_failure(exc: Exception) -> str:
    """The failure text of a result or caller-asks outcome the route's reply mapping refused."""
    return f"reply_expr error: {exc}"


async def _run_tool_turn(
    route: ConversationRoute,
    text: str,
    thread_id: str,
    client_address: str,
    person: Person | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    *,
    record: ConversationRecord,
    batch: Batch,
    reply_window: ReplyWindow,
    unseen: ThreadUnseen,
) -> tuple[_ToolOutcome, TargetAction]:
    """Dispatch one tool turn as the route's runs_as key; return its resolved outcome and target action.

    The turn is one bind of the route's key: the door contract, the dispatch and the reply
    mapping render and run under it; a refused bind or use is the turn's error outcome.

    The outcome is a :class:`_SilentOutcome` or a :class:`_ResolvedOutcome`; the target action is
    what the visit did with the tool, heard from its acts.
    Stateless per message — no conversation memory. The inbound payload maps to
    the tool kwargs (``start_expr`` or a fixed
    ``{message, sender, our_identity, channel, route, turn}``), the tool runs under
    the bound execution identity (whose ``run_tool`` seam authorizes the dispatch), and the
    result maps to the reply (``reply_expr`` or a null/string pass-through). The payload
    always carries ``thread_id`` — this turn's canonical thread id, the same opaque string the
    thread doors address (``DELETE /api/conversations/{route_name}/thread?thread_id=``) — so a
    ``start_expr`` can thread the conversation id through to the tool's kwargs. The payload
    carries ``person_id`` and ``person_addresses`` IFF the target has multichannel on;
    ``sender`` stays the sending address either way. Non-empty ``params`` nest under a
    ``params`` key (never merged into the root); ``None``/empty leave the payload unchanged.
    A structured inbound ``form`` (an ask-less form's submission) rides the payload under a
    ``form`` key ONLY when the inbound carried one, so an existing ``start_expr`` over a
    form-less inbound sees a byte-identical payload; the default no-``start_expr`` kwargs
    stay the fixed ``{message, sender, our_identity, channel, route, turn}`` either way — a route maps the form
    deliberately or not at all. The caller-set opaque ``form_tag`` that rode back with that submission rides the
    payload under a ``form_tag`` key beside ``form``, present under the SAME rule — ONLY when the
    submission carried one. Structured inbound ``attachments`` (the participant's media, as JSON ``MediaItem``
    objects, every gathered message's in order under ``deliver="all"``) and a ``location`` (a JSON
    ``LocationElement``) ride the payload under those stable keys under the SAME rule — present ONLY when the
    inbound carried them, so a media-/location-unaware route sees a byte-identical payload and still reads the
    whole turn as ``message``.
    Every tool turn's payload carries a generic ``turn`` block (:func:`_turn_block`);
    an EVENT turn additionally carries ``event`` and nulls ``message``/``sender``.
    A reply that is ``None`` or blank is a deliberate silent outcome; a mapping fault, a
    denied or failed dispatch, or a wrong-typed result is a client-safe ``error`` outcome
    whose detail is logged, never delivered.

    A failed run RAISES :class:`~tai42_contract.interactions.RunTerminalFailed`, caught here as
    that SAME ``error`` outcome: the failure's OPAQUE payload is recorded WHOLE as the detail (no
    key read out of it) and the participant reads what :func:`failure_line` resolves: the failure's
    own ``reply``, else the route's client-safe error on a message turn, else nothing. A RETURNED
    value is a success the route's ``reply_expr`` maps with no status inspection.

    The generic completion continuation (:data:`DELIVER_TOOL_COMPLETION_NAME`) is bound for
    the dispatch's duration; the park records this turn's thread off the turn's door context
    beside it. It lets ANY parking tool async-park with a path back to this thread: when the
    parked tool's own resumer drives to a clean terminal out of band, it fires the completion
    with that address so the deferred outcome is mapped through the route's ``reply_expr`` and
    posted back here. A tool that never parks never fires it; the turn stays byte-identical to
    a plain dispatch. The platform learns nothing of the tool's resume machinery — only that a
    park may deliver later through this bound address.

    A target whose tool declares the run kind ``model-call`` takes the route's model-call arguments
    and hands its lines over on the record (:mod:`~tai42_skeleton.conversations.turn.model_call`): a
    start input that sets the ``thread`` the route owns fails the turn before any dispatch, and where
    the call did not mark its hand-over receipt the turn records ``target_action`` ``"none"``.
    """
    acts = _VisitActs()
    payload = turn_payload(
        route,
        text,
        client_address,
        thread_id,
        record=record,
        batch=batch,
        person=person,
        params=params,
        form=form,
        form_tag=form_tag,
        attachments=attachments,
        location=location,
        reply_window=reply_window,
        unseen=unseen,
    )
    # One bind spans the turn: the door contract, the dispatch and the reply mapping all run
    # as the route's key.
    async with AsyncExitStack() as turn_bind:
        bound = await bind_route_turn(turn_bind, route)
        if not isinstance(bound, CallerIdentity):
            return bound, acts.action
        # The run's currently parked interactions on this turn's subject, read once and bound as
        # ``$parked`` in every door jq, dumped to the one compact shape every door presents.
        parked = parked_entries_for_jq(await list_parked())
        try:
            contract = await evaluate_door_contract(route, payload, parked)
        except Exception as exc:
            # VALUE-FREE: a jq runtime error embeds the offending payload input (which now
            # carries opaque entry params) in its text, and this detail is both logged and
            # persisted into the record — so it names the error CLASS only, never its message
            # and never ``exc_info``. The adjacent tool-run/reply-mapping paths keep their
            # diagnosable text: they render the tool's own output, not the platform's jq input.
            logger.exception(
                "conversations: evaluating the door contract for route %r failed with %s",
                route.route_name,
                type(exc).__name__,
            )
            return _tool_error(f"door contract error ({type(exc).__name__})"), acts.action
        try:
            face = await model_call_face(route.target_name)
            if face is None:
                kwargs, start_requested = _start_kwargs(payload, contract.start)
            else:
                kwargs, start_requested = model_call_start(
                    face, contract.start, payload, text=text, attachments=attachments, unseen=unseen
                )
        except ModelCallInputError as exc:
            return _tool_error(str(exc)), acts.action
        owned = owned_arguments(face, thread_id) if face is not None else {}
        # The route's optional door binding, read from the target config; handed to ``visit``, which
        # deposits it around ``start`` alone. A route with no binding deposits nothing.
        target_config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        route_state_binding = target_config.state_binding if target_config is not None else None
        hand_over: AbstractAsyncContextManager[HandOverReceipt | None] = (
            model_call_hand_over(record, unseen) if face is not None and start_requested else nullcontext()
        )
        receipt: HandOverReceipt | None = None
        try:
            async with hand_over as receipt:
                outcome = await _drive_visit(
                    route,
                    thread_id,
                    message_id=record.message_id,
                    inbound_kind=record.inbound_kind,
                    contract=contract,
                    kwargs=kwargs,
                    start_requested=start_requested,
                    route_state_binding=route_state_binding,
                    owned=owned,
                    on_act=acts.notice,
                )
        except TurnSupersededError as exc:
            # The tool read the pending seam and yielded to a newer message: resolve the turn
            # ``superseded`` exactly as the cancel watcher does — no reply, no error reply, no
            # delivery. Caught BEFORE the generic arm so a yield is never mistaken for a turn error.
            return _SupersededOutcome(exc.successor_id), _target_action(acts, receipt)
        except RunTerminalFailed as exc:
            # The run reached a failed terminal: the failure is RAISED (never a returned status-keyed
            # value), carrying the driver's outcome as an OPAQUE payload. Record the payload WHOLE as
            # the turn's failure detail — no key is read out of it — and carry the target's reply when
            # the failure has one; the line the participant reads is resolved at the record seam
            # (``failure_line``). Caught BEFORE the generic arm so the payload is preserved as the detail
            # rather than collapsed to ``str(exc)``.
            failed = _terminal_failure(exc)
            logger.exception("conversations: tool turn for route %r failed: %s", route.route_name, failed.error)
            return failed, _target_action(acts, receipt)
        except PermissionDeniedError as exc:
            return _tool_error(f"turn denied: {exc}"), _target_action(acts, receipt)
        except Exception as exc:
            logger.exception("conversations: tool turn for route %r failed", route.route_name, exc_info=exc)
            return _tool_error(f"turn error: {exc}"), _target_action(acts, receipt)
        turn = cast("dict[str, object]", payload["turn"])
        return await _outcome_of_visit(route, outcome, turn=turn, parked=parked), _target_action(acts, receipt)


def _target_action(acts: _VisitActs, receipt: HandOverReceipt | None) -> TargetAction:
    """What the turn did with its target: the visit's act, ``"none"`` where a model call did not mark its receipt."""
    if receipt is not None and not receipt.marked:
        return "none"
    return acts.action


def _default_tool_kwargs(payload: dict[str, object]) -> dict[str, object]:
    """The fixed default kwargs a route with no ``start_expr`` dispatches.

    The set is ``{message, sender, our_identity, channel, route, turn}`` (plus ``event``
    on an event turn). ``our_identity`` and ``channel`` are the line the turn arrived on (both null on
    the api door, which carries no line); ``route`` is the conversation route's name,
    a non-blank string on every door — so a tool with no custom mapping still sees
    which line and route the turn entered through.
    """
    kwargs: dict[str, object] = {
        "message": payload["message"],
        "sender": payload["sender"],
        "our_identity": payload["our_identity"],
        "channel": payload["channel"],
        "route": payload["route"],
        "turn": payload["turn"],
    }
    if "event" in payload:
        kwargs["event"] = payload["event"]
    return kwargs


def _start_kwargs(payload: dict[str, object], start: object) -> tuple[dict[str, object], bool]:
    """The tool kwargs to dispatch and whether a start runs at all.

    :data:`DOOR_START_DEFAULT` (no ``start_expr``) → the fixed default kwargs, start runs;
    ``None`` (``start_expr`` yielded null) → start nothing; a dict → those kwargs, start runs.
    """
    if start is DOOR_START_DEFAULT:
        return _default_tool_kwargs(payload), True
    if start is None:
        return {}, False
    return cast("dict[str, object]", start), True


async def _outcome_of_visit(
    route: ConversationRoute, outcome: VisitOutcome, *, turn: dict[str, object], parked: list[dict[str, Any]]
) -> _ToolOutcome:
    """Map a :class:`VisitOutcome` to the turn's outcome.

    ``result`` → the started run's final result mapped through the disposition chain; ``asks`` → the
    caller asks mapped through ``reply_expr`` (``.`` = null, ``$asks`` = the entries) or silent with
    no ``reply_expr``; ``parked`` (only user asks left) → silent with its reply pending, the reply
    delivering when the parked run resumes; ``none`` (nothing ran) → silent.
    """
    if outcome.kind == "result":
        return await _tool_outcome_of_result(route, outcome.result, turn=turn, parked=parked)
    if outcome.kind == "asks":
        return await mapped_reply(route, None, turn=turn, asks=parked_entries_for_jq(outcome.asks), parked=parked)
    return _SilentOutcome(reply_pending=outcome.kind == "parked")


async def _tool_reply(
    route: ConversationRoute,
    result: object,
    *,
    turn: dict[str, object] | None,
    asks: list[dict[str, Any]],
    parked: list[dict[str, Any]],
) -> str | list[AnswerPart] | None:
    """The reply a started run's outcome maps to.

    Either ``None`` for a silent outcome, a single string, or an ORDERED LIST OF
    RICH :class:`AnswerPart` messages the delivery machine sends as separate
    messages in order. No ``reply_expr`` → the result must itself be ``None``, a
    string, or a list (so a caller-asks outcome, whose ``result`` is null, is silent).
    Otherwise the jq program over the run's result as ``.`` (null for a caller-asks outcome),
    with ``$turn`` (this turn's ids/subject, null on a late delivery whose record aged out),
    ``$asks`` (the caller ask entries, empty on a plain result) and ``$parked`` (the run's parked
    interactions) bound beside it; it MUST emit exactly one value and it MUST be null, a string,
    or an array.

    A reply ARRAY is the multi-message authoring surface: each element is EITHER a plain
    string (shorthand for a text-only part) or a part OBJECT (``{message, media?, options?,
    template?}``) — both normalize to the one internal :class:`AnswerPart` model. An empty
    array, a blank string element, or a malformed part object (an unknown key, a bad shape) is
    a loud ``ValueError`` — never silently coerced (order is meaning; parts are strict from
    birth).
    """
    if route.reply_expr is None:
        if result is None or isinstance(result, str):
            return result
        if isinstance(result, list):
            return _checked_reply_parts(result)
        raise ValueError(
            "a tool target with no reply_expr must return null, a string, or a list of parts, "
            f"returned {type(result).__name__}"
        )
    # Render the templated reply_expr to its jq program IMMEDIATELY before evaluating it; a
    # by-id text whose stored resource cannot be fetched raises here and is surfaced as the
    # route's loud reply_expr error.
    program = await tai42_app.storage.resource_manager.render_templated_text(route.reply_expr)
    # Bounded at one, so an over-emitting program is capped rather than materialized whole. The
    # result is the ``.`` (null when the run asked its caller); ``$turn`` / ``$asks`` / ``$parked``
    # ride beside it (``$turn`` null on a late delivery whose originating record has aged out).
    values = await run_jq_bounded(program, result, 1, variables={"turn": turn, "asks": asks, "parked": parked})
    if len(values) != 1:
        raise ValueError(f"reply_expr must emit exactly one value, emitted {'more than one' if values else 'none'}")
    reply = values[0]
    if reply is None or isinstance(reply, str):
        return reply
    if isinstance(reply, list):
        return _checked_reply_parts(reply)
    raise ValueError(f"reply_expr must emit null, a string, or an array of parts, emitted {type(reply).__name__}")


def _checked_reply_parts(value: list[object]) -> list[AnswerPart]:
    """A tool reply array normalized to ordered :class:`AnswerPart` messages.

    Non-empty, and every element EITHER a plain string (a text-only part) or a
    part object. A blank string, a malformed/unknown-key part object
    (``AnswerPart`` is ``extra="forbid"``), or an unsupported element type is a
    loud ``ValueError`` — an empty array has no message to send, and a bad element
    would deliver an empty or garbled part.
    """
    if not value:
        raise ValueError("a tool reply array must carry at least one message, emitted an empty array")
    parts: list[AnswerPart] = []
    for index, element in enumerate(value):
        if isinstance(element, str):
            if not element.strip():
                raise ValueError(f"tool reply array element {index} is a blank string; a text part must be non-blank")
            parts.append(_text_part(element))
        elif isinstance(element, dict):
            try:
                parts.append(AnswerPart.model_validate(element))
            except ValueError as exc:
                raise ValueError(f"tool reply array element {index} is not a valid part: {exc}") from exc
        else:
            raise ValueError(  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
                f"tool reply array element {index} must be a string or a part object, got {type(element).__name__}"
            )
    return parts


def _reply_parts(reply: str | list[AnswerPart] | None) -> list[AnswerPart] | None:
    """The ordered parts a :func:`_tool_reply` result delivers, or ``None`` for a silent outcome.

    A ``None`` reply and a blank single string are both silent; a non-blank
    single string is one text part; a list is already normalized and validated by
    :func:`_tool_reply`, so it passes through as the ordered parts.
    """
    if reply is None:
        return None
    if isinstance(reply, str):
        return [_text_part(reply)] if reply.strip() else None
    return reply
