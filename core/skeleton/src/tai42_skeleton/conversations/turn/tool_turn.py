"""Dispatch one tool turn to its resolved outcome.

The inbound payload maps to the tool kwargs, the tool runs under the bound execution
identity with the generic tool-route completion bound, and the raw result maps to the
reply (or to a silent/error outcome).
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from typing import TYPE_CHECKING, Any, Literal, cast

from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ROUTE_KIND, ConversationRoute, HandOverReceipt, Person, TurnSupersededError
from tai42_contract.interactions import (
    LocationElement,
    MediaItem,
    RunTerminalFailed,
    ToolHandOver,
    VisitOutcome,
    declare_caller_ask_landing,
    reset_park_completion,
    set_park_completion,
)
from tai42_contract.states.binding import StateBinding
from tai42_contract.tools import tool_call_frame
from tai42_kit.interactions import door_contract_view
from tai42_kit.interactions.door_contract import DOOR_START_DEFAULT, evaluate_door_contract, parked_entries_for_jq
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.target_validators import caller_ask_landing_for_tool_route
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import FileOutcomes
from tai42_skeleton.conversations.turn.dispatch import _VisitActs
from tai42_skeleton.conversations.turn.message_media import named_media_ids
from tai42_skeleton.conversations.turn.model_call import (
    ModelCallInputError,
    model_call_face,
    model_call_hand_over,
    model_call_start,
    owned_arguments,
    record_turn_memory,
)
from tai42_skeleton.conversations.turn.outcome import (
    _SilentOutcome,
    _SupersededOutcome,
    _terminal_failure,
    _tool_error,
    _ToolOutcome,
)
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn.route_identity import bind_route_turn
from tai42_skeleton.conversations.turn.route_reply import mapped_reply
from tai42_skeleton.interactions.hand_over import hand_over
from tai42_skeleton.interactions.parked_runs import list_parked
from tai42_skeleton.media_formats.convert import ConvertingPlace, convert_files, with_converted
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


async def _route_contract(
    route: ConversationRoute, payload: dict[str, object], parked: list[dict[str, Any]]
) -> DoorContractOutcome:
    """The route's door programs evaluated over ``payload``, composed in the route owner's view of the jq library."""
    async with door_contract_view(route, route.owner):
        return await evaluate_door_contract(route, payload, parked)


async def _drive_visit(
    route: ConversationRoute,
    thread_id: str,
    *,
    message_id: str,
    client_address: str,
    inbound_kind: Literal["message", "event"],
    contract: DoorContractOutcome,
    kwargs: dict[str, object],
    start_requested: bool,
    model_call: bool,
    route_state_binding: StateBinding | None,
    owned: Mapping[str, object],
    on_act: Callable[[VisitAct], Awaitable[None]],
) -> VisitOutcome:
    """Hand the route's message to its tool through the one hand-over, which drives the shared visit; its outcome.

    Run under the turn's bound execution identity (its ``run_tool`` seam authorizes the
    dispatch and it is the run's fire authority a detached resume re-binds) and the bound generic
    tool-route completion, under which the outermost minting call frame reads that completion as this
    run's out-of-band delivery address. ``visit`` deposits the route's ``state_binding`` around
    ``start`` alone — never around a resume/take/cancel continuation; ``owned``, the arguments the route
    owns on the start, are written over its input after that binding's injections. ``model_call`` is the
    turn's one answer to whether the target runs a model call. ``on_act`` hears the visit's acts. The
    caller owns the denied/failed dispatch guards.
    """
    # ``completion_delivery`` imports this module, so the constant is read lazily to keep
    # the door↔turn package free of an import cycle.
    from tai42_skeleton.conversations.turn.completion_delivery import DELIVER_TOOL_COMPLETION_NAME

    # Bind the generic tool-route completion for the turn: a parking tool captures it, and its
    # resumer fires the deferred outcome back to this turn's participant out of band. A
    # non-parking tool never reads it. Pin the ORIGINATING route and the participant's address on it
    # (who the run answers), this turn's ``message_id`` (the late-path
    # deliverer rebuilds ``$turn`` from that stored record), who sent the turn
    # (``inbound_kind``, which decides whether a failure owes the participant a line) and the
    # tool it runs (``target_name``, the minted outcome's target). A linked person may write from a
    # different route before the resume, and the completion must map the outcome through THIS
    # route's reply_expr, not the route the thread's newest record names. Reset in a
    # finally so it never leaks past the turn.
    completion_token = set_park_completion(
        DELIVER_TOOL_COMPLETION_NAME,
        {
            "route_name": route.route_name,
            "client_address": client_address,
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
            return await accessors._tools().run_tool(
                route.target_name, kwargs, offload_sync=True, extras=extras, retry=route.retry
            )

    try:
        # The outermost minting call frame in its DOOR form (name=None): it mints the run's
        # delivery id and reads the bound completion as its out-of-band address (so a park
        # captures the route's real address, never None) and pushes no chain entry, for a start
        # AND a resume turn alike. The declared caller-ask landing wraps the dispatch so a model
        # call's caller ask is judged by THIS route's reply/resume fact, as the bind check judges it.
        # Any other tool target makes NO claim (``None``): it binds its own resume continuation and
        # delivers back through the park-completion binding.
        landing = caller_ask_landing_for_tool_route(route, model_call=model_call)
        with tool_call_frame(), declare_caller_ask_landing(landing):
            return await hand_over(
                ToolHandOver(
                    target_name=route.target_name,
                    cancel=contract.cancel,
                    resume=contract.resume,
                    start=_start if start_requested else None,
                    extras=contract.extras,
                    state_binding=route_state_binding,
                    binding_owner=route.owner,
                    receives_outcome=True,
                    on_act=on_act,
                )
            )
    finally:
        reset_park_completion(completion_token)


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


async def _converted_files(route: ConversationRoute, files: list[MediaItem]) -> FileOutcomes:
    """Convert ``files`` by the route's lines, under the bound identity; each outcome by its file's url."""
    place = ConvertingPlace(ROUTE_KIND, route.route_name)
    gone = await convert_files(place, route.conversions, route.owner, named_media_ids(files))
    handed_on = await with_converted({item.url: item for item in files}.values(), route.conversions, gone)
    return {item.url: item.converted for item in handed_on if item.converted is not None}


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
    locales: tuple[str, ...],
    reply_window: ReplyWindow,
    unseen: ThreadUnseen,
) -> tuple[_ToolOutcome, TargetAction]:
    """Dispatch one tool turn as the route's runs_as key; return its resolved outcome and target action.

    The turn is one bind of the route's key: the conversion of the turn's files, the door contract, the dispatch and
    the reply mapping render and run under it; a refused bind or use is the turn's error outcome.

    The outcome is a :class:`_SilentOutcome` or a :class:`_ResolvedOutcome`; the target action is
    what the visit did with the tool, heard from its acts.
    Each message is its own dispatch; the route keeps no conversation memory for the tool, and a model-call
    target keeps its own in its thread (below). The inbound payload maps to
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
    The files of the turn and of what the target missed are converted by the route's ``conversions`` before the
    payload is built, which carries each one's outcome on the file; a conversion that fails does not stop the turn.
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
    the dispatch's duration, naming the route and the participant's address. It lets ANY parking
    tool async-park with a path back to this participant: when the parked
    tool's own resumer drives to a clean terminal out of band, it fires the completion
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
    # One bind spans the turn: the conversion, the door contract, the dispatch and the reply mapping
    # all run as the route's key.
    async with AsyncExitStack() as turn_bind:
        bound = await bind_route_turn(turn_bind, route)
        if not isinstance(bound, CallerIdentity):
            return bound, acts.action
        payload = turn_payload(
            route,
            text,
            client_address,
            thread_id,
            record=record,
            batch=batch,
            person=person,
            locales=locales,
            params=params,
            form=form,
            form_tag=form_tag,
            attachments=attachments,
            location=location,
            reply_window=reply_window,
            unseen=unseen,
            converted=await _converted_files(route, [*(attachments or []), *unseen.media]),
        )
        # The run's currently parked interactions on this turn's subject, read once and bound as
        # ``$parked`` in every door jq, dumped to the one compact shape every door presents.
        parked = parked_entries_for_jq(await list_parked())
        try:
            contract = await _route_contract(route, payload, parked)
        except Exception as exc:
            # VALUE-FREE: a jq runtime error embeds the offending payload input (the
            # participant's text and opaque entry params) in its text, and this detail is both
            # logged and persisted into the record — so it names the error CLASS only, never its
            # message and never ``exc_info``.
            logger.error(  # noqa: TRY400 the error's text can repeat what a person typed, so no traceback
                "conversations: evaluating the door contract for route %r failed with %s",
                route.route_name,
                type(exc).__name__,
            )
            return (
                _tool_error(f"door contract error ({type(exc).__name__})", failure_kind="door_contract_failed"),
                acts.action,
            )
        try:
            face = await model_call_face(route.target_name)
            if face is None:
                kwargs, start_requested = _start_kwargs(payload, contract.start)
            else:
                kwargs, start_requested = model_call_start(
                    face, contract.start, payload, text=text, attachments=attachments, unseen=unseen
                )
        except ModelCallInputError as exc:
            return _tool_error(error_text(exc)), acts.action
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
            if face is not None and face.thread and start_requested:
                await record_turn_memory(route, thread_id)
            async with hand_over as receipt:
                outcome = await _drive_visit(
                    route,
                    thread_id,
                    message_id=record.message_id,
                    client_address=client_address,
                    inbound_kind=record.inbound_kind,
                    contract=contract,
                    kwargs=kwargs,
                    start_requested=start_requested,
                    model_call=face is not None,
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
            # rather than collapsed to the exception's text.
            failed = _terminal_failure(exc)
            logger.exception("conversations: tool turn for route %r failed: %s", route.route_name, failed.error)
            return failed, _target_action(acts, receipt)
        except PermissionDeniedError as exc:
            denied = _tool_error(f"turn denied: {error_text(exc)}", failure_kind="denied")
            return denied, _target_action(acts, receipt)
        except Exception as exc:
            logger.exception("conversations: tool turn for route %r failed", route.route_name, exc_info=exc)
            return _tool_error(f"turn error: {error_text(exc)}"), _target_action(acts, receipt)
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
