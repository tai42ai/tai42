"""Resumed-answer delivery — the two park-completion tools.

A parked agent turn and a parked tool turn each deliver their deferred outcome back into
the originating thread through a completion continuation bound around the run; these two
tools reverse the thread and mint the resumed outcome as a record through the same outcome seam a
live turn takes (:func:`_outcome_fields`).
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from tai42_contract.conversations import AnswerPart, ConversationRoute
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    PARK_COMPLETION_WITHDRAWN,
    DeliveryAddress,
    validate_reply_text,
)
from tai42_contract.tools import ResultCheck, ResultRefused

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.delivery import spawn_delivery
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TurnTarget
from tai42_skeleton.conversations.person_thread import newest_person_thread_record
from tai42_skeleton.conversations.thread_ids import BRIDGE_THREAD_PREFIX, PersonThreadId, ThreadIdError, parse_thread_id
from tai42_skeleton.conversations.turn.agent_reply import agent_terminal_outcome
from tai42_skeleton.conversations.turn.context import _turn_block
from tai42_skeleton.conversations.turn.errors import CompletionDeliveryError
from tai42_skeleton.conversations.turn.failed_turn import announce_failed_turn
from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _ResolvedOutcome,
    _SilentOutcome,
    _tool_error,
    outcome_check,
)
from tai42_skeleton.conversations.turn.record import _new_record, _outcome_fields
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.tool_turn import _reply_parts, _tool_reply
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_unseen
from tai42_skeleton.interactions.authorization import assert_delivery_authorized
from tai42_skeleton.interactions.terminal_failure import failed_outcome_detail

logger = logging.getLogger("tai42_skeleton.conversations.turn")

# The registered name of the hidden completion-delivery tool. The conversation door binds it
# (``set_park_completion``) around an agent turn, carrying this turn's thread on the delivery
# address, so an async ``ask`` may park with a path back to this thread; the platform fires it
# with the generic contract payload (the address's context merged with ``{thread_id, result,
# completion_id, status}``, plus ``reply`` on a failed fire whose failure carries one) and it
# mints the outcome's record + spawns its delivery. Must equal the registered tool name.
COMPLETION_TOOL_NAME = "conversation_deliver"

# The registered name of the hidden GENERIC tool-route completion-delivery tool. The
# conversation door binds it (``set_park_completion``) around a TOOL turn, carrying this
# turn's thread on the delivery address AND the originating route name, message id and inbound
# kind, so ANY parking
# tool may async-park with a path back to this thread; the parked tool's own resumer fires it
# with the deferred outcome and it maps that through the originating route's ``reply_expr`` +
# spawns delivery. Must equal the registered tool name. Knows nothing of the parking tool —
# only the route contract.
DELIVER_TOOL_COMPLETION_NAME = "deliver_tool_completion"

# Recorded as the sending principal on a completion-delivered record — a namespaced system
# sentinel (no operator answered by hand) that cannot collide with a looked-up user id.
_COMPLETION_PRINCIPAL = "system:agent-resume"


async def _parked_turn(message_id: str | None) -> ConversationRecord | None:
    """The originating intake record of the parked turn the completion binding names.

    ``None`` when no id was carried or the record has aged out of retention. Read for the reply's
    ``$turn`` mapping only (:func:`_rebuilt_turn`); the completion's target is bound on the
    completion itself, so a record past retention never costs the completion its target.
    """
    if not message_id:
        return None
    return await cache.get_conversations_manager().records.get_record(message_id)


async def _parked_unseen(parked: ConversationRecord, target: TurnTarget) -> ThreadUnseen:
    """The unseen of the parked turn's thread for ``target``, as of the completion.

    :func:`read_unseen` with no batch of its own and the parked record as the newest the completion
    answers. A failed read raises.
    """
    return await read_unseen(
        parked.route_name,
        parked.thread_id,
        target=target,
        skip=frozenset(),
        after=(parked.created_at, parked.message_id),
    )


async def _rebuilt_turn(
    parked: ConversationRecord | None,
    route: ConversationRoute,
    *,
    target: TurnTarget,
    delivery_route: ConversationRoute,
    client_address: str,
) -> dict[str, object] | None:
    """Rebuild the ``$turn`` block a late reply maps against, from the turn's originating intake record.

    Builds from ``parked`` (:func:`_parked_turn`) the SAME generic ``turn`` block a live tool turn
    surfaces, so an out-of-band reply reads ``$turn`` symmetric to a live one. ``None`` without a
    parked record — ``reply_expr`` then reads ``$turn`` as null rather than a guessed value.

    ``route`` is the route the reply maps through; ``delivery_route`` and ``client_address`` are the
    target the reply is sent to. The block's ``reply_window`` is read FRESH for that target, so a
    long run sees the window as it stands when it replies. Its ``unseen`` is read the same way for
    ``target``, as of the reply (:func:`_parked_unseen`), for the reply's mapping only: the target is
    handed what landed while its run was parked at its next turn. A failed read raises to the caller.
    """
    if parked is None:
        return None
    window = await read_turn_reply_window(delivery_route.channel, delivery_route.our_identity, client_address)
    unseen = await _parked_unseen(parked, target)
    return _turn_block(parked, route, person=None, thread_id=parked.thread_id, reply_window=window, unseen=unseen)


async def resolve_completion_target(thread_id: str) -> tuple[ConversationRoute, str]:
    """Reverse a parked bridge ``thread_id`` to the ``(route, client_address)`` a resumed answer targets.

    A route-keyed thread (``bridge:{route_name}:{address}``) carries both directly. A LINKED
    person's aggregated thread (``bridge:@person:{id}``) has no single address, so the reply
    returns to where they LAST wrote from — the route + client_address of the newest record
    that is not a send record. A thread outside the reserved namespace, an unknown/deleted
    route, or a person thread with no such record raises loudly rather than delivering to a
    guessed target.
    """
    try:
        parsed = parse_thread_id(thread_id)
    except ThreadIdError as exc:
        if not thread_id.startswith(BRIDGE_THREAD_PREFIX):
            raise CompletionDeliveryError(f"thread {thread_id!r} is not a reserved bridge thread") from exc
        raise CompletionDeliveryError(f"parked thread {thread_id!r} is not a route-keyed bridge thread") from exc
    if isinstance(parsed, PersonThreadId):
        manager = cache.get_conversations_manager()
        person = await manager.persons.get_by_id(parsed.person_id)
        if person is None:
            raise CompletionDeliveryError(f"no person for parked thread {thread_id!r}")
        record = await newest_person_thread_record(manager.records, person, thread_id)
        if record is None:
            raise CompletionDeliveryError(f"person thread {thread_id!r} holds no record to infer a send target from")
        route_name, client_address = record.route_name, record.client_address
    else:
        route_name, client_address = parsed.route_name, parsed.client_address
    route = await cache.get_conversations_manager().get_route(route_name)
    if route is None:
        raise CompletionDeliveryError(f"route {route_name!r} for parked thread {thread_id!r} no longer exists")
    return route, client_address


async def _tool_mapping_routes(
    thread_id: str, route_name: str | None
) -> tuple[ConversationRoute, str, ConversationRoute]:
    """The delivery route, client address and mapping route of a resumed tool outcome.

    The delivery target reverses ``thread_id`` (:func:`resolve_completion_target`). The mapping
    route is the ORIGINATING route ``route_name`` pinned at park time, not the reversed delivery
    route — a linked person may have written from a different route since the park, whose
    reply_expr would map the terminal wrongly; ``None`` (no pin) maps through the delivery route. A
    pinned route that no longer exists raises :class:`CompletionDeliveryError`.
    """
    route, client_address = await resolve_completion_target(thread_id)
    if route_name is None:
        return route, client_address, route
    pinned = await cache.get_conversations_manager().get_route(route_name)
    if pinned is None:
        raise CompletionDeliveryError(
            f"originating route {route_name!r} for parked thread {thread_id!r} no longer exists"
        )
    return route, client_address, pinned


async def _resumed_tool_parts(
    result: Any,
    *,
    mapping_route: ConversationRoute,
    delivery_route: ConversationRoute,
    client_address: str,
    target: TurnTarget,
    parked: ConversationRecord | None,
) -> list[AnswerPart] | None:
    """The ordered parts a resumed tool's successful ``result`` delivers, or ``None`` for a silent outcome.

    ``$turn`` is rebuilt from the originating record ``parked`` (:func:`_rebuilt_turn`) and ``result`` maps
    through ``mapping_route``'s reply_expr with the same ordered-parts shape a live tool turn
    delivers. A failed rebuild or mapping raises; :func:`_resumed_tool_failure` is its text.
    """
    turn = await _rebuilt_turn(
        parked, mapping_route, target=target, delivery_route=delivery_route, client_address=client_address
    )
    return _reply_parts(await _tool_reply(mapping_route, result, turn=turn, asks=[], parked=[]))


def _resumed_tool_failure(exc: Exception) -> str:
    """The failure text of a resumed tool result its ``$turn`` rebuild or its mapping refused."""
    return f"mapping the resumed tool result failed: {exc!r}"


def tool_completion_check(delivery: DeliveryAddress) -> ResultCheck | None:
    """The check :func:`deliver_tool_completion` applies to a successful terminal fired to ``delivery``.

    The check refuses exactly what the completion's mapping refuses, with the same text: the
    terminal maps through the pinned route's reply_expr against the rebuilt ``$turn``
    (:func:`_resumed_tool_parts`), and a failed rebuild or mapping is a
    :class:`~tai42_contract.tools.ResultRefused`. Resolving the routes and reading the originating
    record are not the result's to refuse: they raise as they do in the delivery (a route that no
    longer exists is a :class:`CompletionDeliveryError`). ``None`` for an address with no thread,
    whose completion delivers nothing.
    """
    thread_id = delivery.thread_id
    if not thread_id:
        return None
    context = delivery.context or {}

    async def check(result: Any, /) -> None:
        route, client_address, mapping_route = await _tool_mapping_routes(thread_id, context.get("route_name"))
        parked = await _parked_turn(context.get("message_id"))
        try:
            await _resumed_tool_parts(
                result,
                mapping_route=mapping_route,
                delivery_route=route,
                client_address=client_address,
                target=("tool", context["target_name"]),
                parked=parked,
            )
        except Exception as exc:
            raise ResultRefused(_resumed_tool_failure(exc)) from exc

    return check


async def _resumed_agent_outcome(
    value: Any,
    *,
    route: ConversationRoute,
    client_address: str,
    target: TurnTarget,
    parked: ConversationRecord | None,
) -> _SilentOutcome | _ResolvedOutcome | _FailedOutcome:
    """The outcome a resumed agent run's successful ``value`` maps to — the live turn's mapping.

    The run's value maps through
    :func:`~tai42_skeleton.conversations.turn.agent_reply.agent_terminal_outcome`, the same mapping the
    live start and the live resume use. A route with a ``reply_expr`` maps against ``$turn`` rebuilt
    from the originating record ``parked`` (:func:`_rebuilt_turn`); a failed rebuild is the turn's
    failed outcome, as a failed mapping is.
    """
    turn: dict[str, object] | None = None
    if route.reply_expr is not None:
        try:
            turn = await _rebuilt_turn(
                parked, route, target=target, delivery_route=route, client_address=client_address
            )
        except Exception as exc:
            logger.exception(
                "conversations: rebuilding $turn for a resumed agent result on route %r failed", route.route_name
            )
            return _tool_error(f"mapping the resumed agent result failed: {exc!r}")
    return await agent_terminal_outcome(route, value, turn=turn, parked=[])


def agent_completion_check(delivery: DeliveryAddress) -> ResultCheck | None:
    """The check :func:`deliver_agent_completion` applies to a successful terminal fired to ``delivery``.

    It refuses exactly what the completion's mapping (:func:`_resumed_agent_outcome`) records as a
    failed outcome, with the same text
    (:func:`~tai42_skeleton.conversations.turn.outcome.outcome_check`). Resolving the thread and
    reading the originating record are not the result's to refuse: they raise as they do in the
    delivery. ``None`` for an address with no thread, whose completion delivers nothing.
    """
    thread_id = delivery.thread_id
    if not thread_id:
        return None
    context = delivery.context or {}

    async def mapping(value: Any) -> _SilentOutcome | _ResolvedOutcome | _FailedOutcome:
        route, client_address = await resolve_completion_target(thread_id)
        parked = await _parked_turn(context.get("message_id"))
        return await _resumed_agent_outcome(
            value,
            route=route,
            client_address=client_address,
            target=("agent", context["target_name"]),
            parked=parked,
        )

    return outcome_check(mapping)


_TerminalKind = Literal["succeeded", "withdrawn", "failed"]


def _terminal_kind(status: str | None) -> _TerminalKind:
    """The kind of terminal a completion fire's ``status`` names, by the shared contract vocabulary.

    :data:`PARK_COMPLETION_SUCCEEDED` is ``"succeeded"`` (deliver the terminal ``result``);
    :data:`PARK_COMPLETION_WITHDRAWN` is ``"withdrawn"`` (the platform took the run down on
    purpose: deliver nothing and announce nothing); every other shape is ``"failed"`` (a failed
    outcome carrying the run's detail) — the explicit :data:`PARK_COMPLETION_FAILED`, an UNSTAMPED fire
    (``None``: a resumer that predates the status field, or one that simply omits it) and an
    UNRECOGNIZED value alike, because pushing an unknown terminal through the success path would
    deliver a failure payload as if it were the answer. :func:`_announce_non_success` announces
    every ``"failed"`` fire.
    """
    if status == PARK_COMPLETION_SUCCEEDED:
        return "succeeded"
    if status == PARK_COMPLETION_WITHDRAWN:
        return "withdrawn"
    return "failed"


def _admitted_terminal(
    function_name: str, completion_id: str | None, status: str | None, reply: object
) -> tuple[str, _TerminalKind]:
    """Admit a completion fire (delivery-fire authorization, idempotency key, reply); return the id and kind.

    Only the platform's own delivery-ladder fire may pass: a call named at the run-tool door or the
    MCP edge — or one with no completion id — is refused before any record read or mint. A
    ``reply`` read off the wire is validated (:func:`validate_reply_text`, a loud
    :class:`pydantic.ValidationError` on a bad value) and is admitted only on an explicit
    :data:`PARK_COMPLETION_FAILED` fire — the platform puts it on no other — so a reply on any other
    status raises.
    """
    assert_delivery_authorized(completion_id)
    if not completion_id:
        raise ValueError(f"{function_name} requires a completion_id — it is the exactly-once delivery key")
    if reply is not None:
        validate_reply_text(reply)
        if status != PARK_COMPLETION_FAILED:
            raise ValueError(
                f"{function_name}: only a failed terminal carries a reply; completion {completion_id!r} "
                f"has status {status!r}"
            )
    return completion_id, _terminal_kind(status)


def _announce_non_success(tool_name: str, completion_id: str, status: str | None) -> None:
    """Warn that a ``"failed"``-kind fire takes the failed outcome, naming which shape arrived.

    The unstamped and the unrecognized shapes are a version skew between the resumer and this
    delivery tool, and the skew is otherwise INVISIBLE: the fire still returns a minted record,
    so a whole fleet can silently degrade every successful answer into a failed outcome with
    nothing anywhere to see it. This warning is the only detection, so EVERY such fire — the
    explicit failure included — names the completion id and WHICH shape arrived: nothing
    distinguishes a degraded fleet's records from a genuinely failing one's, so both have to be
    visible.
    """
    if status is None:
        reason = "it carried NO status (an unstamped fire — a resumer that predates the status field)"
    elif status == PARK_COMPLETION_FAILED:
        # Phrased about the VALUE, not the sender: a caller whose own default supplies this
        # constant reaches here without having reported anything.
        reason = f"its status is the non-success terminal {PARK_COMPLETION_FAILED!r}"
    else:
        reason = f"it carried the unrecognized status {status!r} (not in the contract vocabulary)"
    logger.warning(
        "conversations: %s (%s) records a failed outcome instead of the result because %s",
        tool_name,
        completion_id,
        reason,
    )


async def _mint_completion(
    *,
    route: ConversationRoute,
    completion_id: str,
    turn_message_id: str | None,
    thread_id: str,
    client_address: str,
    inbound_kind: Literal["message", "event"],
    outcome: _ResolvedOutcome | _FailedOutcome,
    target: TurnTarget,
) -> dict[str, str | None]:
    """Mint a completion's outcome as its record keyed by ``completion_id`` and hand it to delivery.

    The record carries the outcome fields a live turn's record carries (:func:`_outcome_fields` on
    the delivery ``route`` and who sent the turn): an answer, or a failure with its detail kept on
    the record and the line :func:`failure_line` owes. A failure owed no line (a turn the
    participant did not send, failed with no reply) sends nothing — terminal ``silent`` on the
    channel door, an ``error`` marker with no answer on the api door. Once the record is written, a
    failure is announced (:func:`announce_failed_turn`: the ERROR log for a failure owed no line, the
    ``conversations_turn_failed`` event for every failure). Every record but a terminal ``silent``
    one goes to the delivery machine.

    The record carries ``turn_message_id``, the originating turn's intake record id as bound on the
    completion (``None`` for a completion bound to no turn), and ``target``, the target the parked turn
    ran, as bound on the completion: it is
    that target's output delivered late, read as its own line at its next turn. It is not a turn —
    the parked turn is the target's completed turn — so it carries no ``unseen_pending`` and is never
    where a later turn's unseen read stops.
    """
    record = _new_record(
        route=route,
        message_id=completion_id,
        turn_message_id=turn_message_id,
        thread_id=thread_id,
        client_address=client_address,
        caller_principal=_COMPLETION_PRINCIPAL,
        provider_message_id=None,
        inbound_text="",
        inbound_kind=inbound_kind,
        origin="operator",
        **_outcome_fields(
            route.door,
            outcome,
            route,
            inbound_kind=inbound_kind,
            target_action=None,
            target=target,
            unseen_pending=None,
        ),
    )
    await cache.get_conversations_manager().records.create_record(record, route=route, refresh_mode=True)
    await announce_failed_turn(record)
    if record.delivery_status is not DeliveryStatus.SILENT:
        spawn_delivery(completion_id)
    return {"message_id": completion_id}


async def deliver_agent_completion(
    thread_id: str | None = None,
    result: Any = None,
    completion_id: str | None = None,
    status: str | None = None,
    message_id: str | None = None,
    reply: str | None = None,
    *,
    inbound_kind: Literal["message", "event"],
    target_name: str,
) -> dict[str, str | None]:
    """Deliver a resumed agent turn's FINAL answer back into its originating thread.

    The completion continuation the conversation door bound around a parked agent turn: a
    resumed run's driver fires it by name with the generic contract payload — the bound context
    (the address's ``thread_id`` and context) merged with ``{result, completion_id, status}``
    — when the run drives to a terminal out of band. It reverses the thread to its route +
    address, mints the outcome as a record keyed by ``completion_id`` (:func:`_mint_completion`),
    and hands it to the SAME delivery machine a produced answer takes — never appending to the
    agent's memory (the resumed run already recorded the answer in its own checkpoint).

    ``status`` names the terminal outcome with the shared contract vocabulary, exactly as the
    tool-route sibling :func:`deliver_tool_completion` reads it (:func:`_terminal_kind`):
    :data:`PARK_COMPLETION_SUCCEEDED` delivers ``result`` as the answer;
    :data:`PARK_COMPLETION_WITHDRAWN` (the platform took the run down on purpose) delivers NOTHING
    — no record read, no thread resolved, no mint, no send, no warning — and returns
    ``{"message_id": None}``, the same answer on every redelivery; every other shape — the explicit
    :data:`PARK_COMPLETION_FAILED`, an UNSTAMPED fire (``None``), and an UNRECOGNIZED value
    alike — is a non-success terminal (an agent route carries no error mapping) recorded as an
    ``error`` outcome carrying the run's detail and delivered as the failed turn's line
    (:func:`failure_line`), so a failed/stopped/aborted resume is never silently dropped and
    a fire this tool cannot read never delivers a non-success payload as if it were the answer.
    Both fail-safe shapes are a resumer/delivery version skew, so each is warned about by
    :func:`_announce_non_success` — that log is their only detection.

    ``completion_id`` is the stable idempotency id of the resolved step: the delivery
    record is keyed by it, so a lease-lapse re-drive that fires the completion a second time
    with the same id finds the record already committed and is a benign no-op — the durable
    record commit is the exactly-once point (as far as the store makes it: the record write is a
    best-effort HSET, so this read-then-write is the caller-side dedupe, not a store-enforced
    uniqueness constraint — two fires racing the same id can both pass the read). A successful
    ``result`` maps exactly as the live turn maps its run's value (:func:`_resumed_agent_outcome`):
    a blank answer, or a success fire carrying NO ``result`` at all, is the live turn's empty-answer
    failure, so it is never a silent non-delivery. Returns ``{"message_id": completion_id}`` for
    the minted (or already minted) record. An unresolvable thread raises
    :class:`CompletionDeliveryError` loudly.

    ``thread_id`` is defaulted only so a fire carrying NO delivery address is handled rather
    than crashing the resumer: nothing reverses a completion id to a thread, so such a fire is a
    LOGGED no-op returning ``{"message_id": None}``. Every binding this module makes carries the
    address.

    The two missing halves are answered differently ON PURPOSE. A missing ``completion_id``
    RAISES: it is the idempotency key and nothing can guess a stable one, so delivering anyway
    would risk a duplicate reply on every retry — worse for the person reading the thread than a
    bounded retry of a malformed fire. A missing ``thread_id`` DROPS: the payload is permanently
    unroutable, so raising would only buy an unending retry storm against a fire no attempt can
    ever land.

    ``message_id`` is the originating turn's intake record id, carried on the completion binding so
    a ``reply_expr`` reply rebuilds ``$turn`` from that record (:func:`_rebuilt_turn`).
    ``inbound_kind`` is who sent the originating turn, carried on the same binding: a failure of a
    turn the participant sent (``"message"``) delivers the route's fixed text when the run gave no
    reply, and one the participant did not send (``"event"``) delivers nothing then — its record
    carries the error and the ERROR log names it. Required: a fire without it fails on the call.

    ``target_name`` is the agent the parked turn ran, carried on the same binding: the minted record
    carries it as its target (:func:`_mint_completion`), so the answer is that agent's own output
    whether or not the originating record is still held. Required: a fire without it fails on the call.

    ``reply`` is the participant-facing text the run's failure carried, present only on a
    :data:`PARK_COMPLETION_FAILED` fire: it is the failed turn's line whoever sent the turn
    (:func:`failure_line`). It is validated at entry, and a reply on any other status raises,
    before any record read or mint (:func:`_admitted_terminal`).
    """
    completion_id, kind = _admitted_terminal("deliver_agent_completion", completion_id, status, reply)
    if kind == "withdrawn":
        # A deliberate takedown: nothing is said to the person, and nothing anchors a record.
        return {"message_id": None}
    existing = await cache.get_conversations_manager().records.get_record(completion_id)
    if existing is not None:
        # A redelivered completion for a step whose durable record already committed (a
        # lease-lapse re-drive): the exactly-once point is passed, so this is a benign no-op.
        # Read BEFORE the address guard, so a re-drive of an already-delivered step takes
        # this benign path even when the second fire lost its address.
        return {"message_id": completion_id}
    if not thread_id:
        # A fire whose completion binding carried no address: nothing can route it and no retry
        # ever will, so it is dropped LOUDLY rather than raising the retriable delivery error.
        logger.error(
            "conversations: an agent park completion (%s) fired with no bound thread_id; it carries no delivery "
            "address, so the resumed answer cannot be routed and is dropped",
            completion_id,
        )
        return {"message_id": None}
    route, client_address = await resolve_completion_target(thread_id)
    target: TurnTarget = ("agent", target_name)
    parked = await _parked_turn(message_id)
    outcome: _ResolvedOutcome | _FailedOutcome
    if kind == "succeeded":
        mapped = await _resumed_agent_outcome(
            result, route=route, client_address=client_address, target=target, parked=parked
        )
        if isinstance(mapped, _SilentOutcome):
            # A designed silent outcome delivers nothing; it re-maps to the same null on a
            # redelivery, so it anchors no record.
            return {"message_id": None}
        outcome = mapped
    else:
        # A non-success terminal: the record keeps the run's detail, and the line is the target's
        # reply when the failure carries one, else what the turn's sender is owed — never the raw
        # terminal detail.
        _announce_non_success(COMPLETION_TOOL_NAME, completion_id, status)
        outcome = _FailedOutcome(error=failed_outcome_detail(result), reply=reply)
    return await _mint_completion(
        route=route,
        completion_id=completion_id,
        turn_message_id=message_id,
        thread_id=thread_id,
        client_address=client_address,
        inbound_kind=inbound_kind,
        outcome=outcome,
        target=target,
    )


async def deliver_tool_completion(
    thread_id: str | None,
    completion_id: str | None,
    result: Any = None,
    status: str | None = PARK_COMPLETION_FAILED,
    route_name: str | None = None,
    message_id: str | None = None,
    reply: str | None = None,
    *,
    inbound_kind: Literal["message", "event"],
    target_name: str,
) -> dict[str, str | None]:
    """Deliver a resumed TOOL route's deferred outcome back into its originating thread.

    The GENERIC sibling of :func:`deliver_agent_completion`: the completion continuation the
    conversation door binds around a parked tool turn. When the parked tool's own resumer
    drives to a clean terminal out of band, the platform fires this by name with the bound
    context (the originating ``route_name``, ``message_id``, ``inbound_kind`` and ``target_name``) plus
    the address's ``thread_id`` and ``{completion_id, result, status}``. It reverses the thread to
    its delivery address (the SAME reversal an agent completion uses — a tool turn runs under the
    same reversible bridge thread), maps the terminal ``result`` through the ORIGINATING route's ``reply_expr`` (the
    SAME mapping the live tool turn applied), mints the outcome as a record keyed by
    ``completion_id`` (:func:`_mint_completion`) and hands it to the SAME delivery machine a
    produced answer takes.

    ``status`` names the terminal outcome with the shared contract vocabulary
    (:func:`_terminal_kind`): :data:`PARK_COMPLETION_SUCCEEDED` maps ``result`` via
    ``reply_expr``; :data:`PARK_COMPLETION_WITHDRAWN` (the platform took the run down on purpose)
    delivers NOTHING — no record read, no thread resolved, no mint, no send, no warning — and
    returns ``{"message_id": None}``, the same answer on every redelivery; every other shape —
    the explicit :data:`PARK_COMPLETION_FAILED`, an UNSTAMPED fire (``None``), and an
    UNRECOGNIZED value alike — is a non-success terminal (the route carries no error mapping)
    recorded as an ``error`` outcome carrying the run's detail, whose line (if any) is the one
    :func:`failure_line` resolves for the originating turn, so a failed/stopped/aborted resume is
    never silently dropped and a fire this tool cannot read never pushes a non-success payload
    through ``reply_expr``. EVERY non-success shape is warned about by
    :func:`_announce_non_success` — that log is the only detection a resumer/delivery version skew
    has, since a degraded fire still mints a record. An OMITTED ``status`` keeps this tool's published
    fail-safe default (:data:`PARK_COMPLETION_FAILED`), so it is reported as that terminal
    rather than as an unstamped fire; an explicit ``None`` on the wire is read as unstamped. A
    ``reply_expr`` the terminal cannot be mapped through is a failed outcome the same way rather
    than crashing the resumer. A success whose reply maps to null/blank is a designed
    silent outcome: nothing is delivered and — being naturally idempotent (a redelivered fire
    re-maps the same result to the same null) — it anchors no record.

    ``route_name`` pins the ORIGINATING route the park started under, bound at park time. The
    reply is mapped through THAT route's ``reply_expr`` — not the route the thread's newest
    record happens to name. A linked multichannel person may write from a DIFFERENT route
    between the park and the resume, and its ``reply_expr`` (or absence of one) would map the
    tool's result wrongly; the pinned route keeps the mapping the one the parking turn owned.
    Delivery still lands where the person last wrote (the reversed thread's address), so a
    channel-hopping person still receives the reply. ``None`` (no pin) maps through the
    reversed delivery route, matching a route-keyed thread where the two are the same route.

    ``completion_id`` is the stable idempotency id of the resolved terminal: the delivery
    record is keyed by it, so a redelivered fire finds the record already committed and is a
    benign no-op (as far as the store makes it — the record write is a best-effort HSET, so this
    read-then-write is the caller-side dedupe, not a store-enforced uniqueness constraint).
    Returns ``{"message_id": completion_id}`` for the minted (or already minted) record, or
    ``{"message_id": None}`` for a silent outcome. Generic: it knows nothing of the parking tool,
    only the route contract and the opaque context it reverses. A vanished originating route
    raises :class:`CompletionDeliveryError` loudly so the resumer's at-least-once seam retains and
    retries rather than dropping the outcome.

    The two halves of the fire's address are guarded differently ON PURPOSE — the same doctrine
    :func:`deliver_agent_completion` states. A missing ``completion_id`` RAISES: it is the
    idempotency key and nothing can guess a stable one, so delivering anyway would key every
    key-less fire onto ONE record — the second such terminal, from an unrelated park, would read
    the first as already delivered and vanish. A missing ``thread_id`` DROPS (logged,
    ``{"message_id": None}``): nothing reverses a completion id to a thread, so the payload is
    permanently unroutable and raising the retriable error would only buy an unending retry storm
    against a fire no attempt can ever land. An unresolvable but PRESENT thread still raises —
    that one can come back (a route can be restored), so it is the resumer's to retry.

    ``message_id`` is the originating turn's intake record id, carried on the completion binding so a
    ``reply_expr`` rebuilds ``$turn`` from that record (:func:`_rebuilt_turn`). ``inbound_kind`` is
    who sent the originating turn, carried on the same binding: a failure of a turn the participant
    sent (``"message"``) delivers the delivery route's fixed text when the run gave no reply, and
    one the participant did not send (``"event"``) delivers nothing then — its record carries the
    error and the ERROR log names it. Required: a fire without it fails on the call.

    ``target_name`` is the tool the parked turn ran, carried on the same binding: the minted record
    carries it as its target (:func:`_mint_completion`), so the outcome is that tool's own output
    whether or not the originating record is still held. Required: a fire without it fails on the call.

    ``reply`` is the participant-facing text the run's failure carried, present only on a
    :data:`PARK_COMPLETION_FAILED` fire: it is the failed turn's line whoever sent the turn
    (:func:`failure_line`). It is validated at entry, and a reply on any other status raises,
    before any record read or mint (:func:`_admitted_terminal`).
    """
    completion_id, kind = _admitted_terminal("deliver_tool_completion", completion_id, status, reply)
    if kind == "withdrawn":
        # A deliberate takedown: nothing is said to the person, and nothing anchors a record.
        return {"message_id": None}
    existing = await cache.get_conversations_manager().records.get_record(completion_id)
    if existing is not None:
        # A redelivered completion for a terminal whose durable record already committed: the
        # exactly-once point is passed, so this is a benign no-op. Read BEFORE the address guard,
        # so a re-fire of an already-delivered terminal takes this benign path even when the
        # second fire lost its address.
        return {"message_id": completion_id}
    if not thread_id:
        # A fire whose completion binding carried no address: nothing can route it and no retry
        # ever will, so it is dropped LOUDLY rather than raising the retriable delivery error.
        logger.error(
            "conversations: a tool park completion (%s) fired with no bound thread_id; it carries no "
            "delivery address, so the resumed outcome cannot be routed and is dropped",
            completion_id,
        )
        return {"message_id": None}
    route, client_address, mapping_route = await _tool_mapping_routes(thread_id, route_name)
    target: TurnTarget = ("tool", target_name)
    parked = await _parked_turn(message_id)
    outcome: _ResolvedOutcome | _FailedOutcome
    if kind == "succeeded":
        try:
            parts = await _resumed_tool_parts(
                result,
                mapping_route=mapping_route,
                delivery_route=route,
                client_address=client_address,
                target=target,
                parked=parked,
            )
        except Exception as exc:
            # A terminal whose ``$turn`` cannot be rebuilt (the reply-window read failed) or that
            # the route's reply_expr cannot map is a failed outcome rather than a crashed resumer or
            # a dropped outcome. Its line resolves through the DELIVERY route (where the record is
            # filed and the participant is conversing), so that route's ``reply_texts.error`` applies.
            logger.exception(
                "conversations: mapping a resumed tool result for route %r failed",
                mapping_route.route_name,
                exc_info=exc,
            )
            outcome = _FailedOutcome(error=_resumed_tool_failure(exc), reply=None)
        else:
            # A resumed tool reply carries the same ordered-parts shape a live tool turn does
            # (null/blank → silent, a string → one message, an array → ordered messages).
            if parts is None:
                # A designed silent outcome delivers nothing; it re-maps to the same null on a
                # redelivery, so it needs no idempotency record.
                return {"message_id": None}
            outcome = _ResolvedOutcome(parts=parts)
    else:
        # A non-success terminal: the route carries no error mapping, so the record keeps the run's
        # detail and the line is the target's reply when the failure carries one, else what the
        # turn's sender is owed on the delivery route — never the raw internal detail.
        _announce_non_success(DELIVER_TOOL_COMPLETION_NAME, completion_id, status)
        outcome = _FailedOutcome(error=failed_outcome_detail(result), reply=reply)
    return await _mint_completion(
        route=route,
        completion_id=completion_id,
        turn_message_id=message_id,
        thread_id=thread_id,
        client_address=client_address,
        inbound_kind=inbound_kind,
        outcome=outcome,
        target=target,
    )
