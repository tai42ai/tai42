"""Resumed-answer delivery — the park-completion tool of a tool turn.

A parked tool turn delivers its deferred outcome into the conversation the participant is in when it
arrives, through a completion continuation bound around the run; this tool places the participant and mints the
resumed outcome as a record through the same outcome seam a live turn takes (:func:`_outcome_fields`).
"""

from __future__ import annotations

import logging
from typing import Any, Literal, NamedTuple

from tai42_contract.access_control import acting_principal
from tai42_contract.conversations import AnswerPart, ConversationRoute
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    PARK_COMPLETION_WITHDRAWN,
    DeliveryAddress,
    validate_reply_text,
)
from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.access_control.user import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.delivery import spawn_delivery
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TurnTarget
from tai42_skeleton.conversations.person_thread import newest_person_thread_record
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.answer_media import write_answer
from tai42_skeleton.conversations.turn.errors import CompletionDeliveryError
from tai42_skeleton.conversations.turn.failed_turn import announce_failed_turn
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _ResolvedOutcome, _SilentOutcome
from tai42_skeleton.conversations.turn.record import _new_record, _outcome_fields
from tai42_skeleton.conversations.turn.route_reply import _reply_parts, _tool_reply, rebuild_late_reply_turn
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread
from tai42_skeleton.conversations.turn.standing_locales import standing_locales
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_unseen
from tai42_skeleton.conversations.turn_sender import participant_sent_turn
from tai42_skeleton.interactions.authorization import assert_delivery_authorized
from tai42_skeleton.interactions.terminal_failure import failed_outcome_detail

logger = logging.getLogger("tai42_skeleton.conversations.turn")

# The registered name of the hidden GENERIC tool-route completion-delivery tool. The
# conversation door binds it (``set_park_completion``) around a TOOL turn, carrying the
# originating route name, the participant's address on it, the message id and inbound
# kind, so ANY parking
# tool may async-park with a path back to this participant; the parked tool's own resumer fires it
# with the deferred outcome and it maps that through the originating route's ``reply_expr`` +
# spawns delivery. Must equal the registered tool name. Knows nothing of the parking tool —
# only the route contract.
DELIVER_TOOL_COMPLETION_NAME = "deliver_tool_completion"

# The sending principal of a completion-delivered record: no person sent it.
_COMPLETION_PRINCIPAL = f"{PLATFORM_PROVENANCE_PREFIX}park-resume"


async def _parked_turn(message_id: str | None) -> ConversationRecord | None:
    """The originating intake record of the parked turn the completion binding names.

    ``None`` when no id was carried or the record has aged out of retention. Read for the reply's
    ``$turn`` mapping (:func:`_resumed_tool_parts`) and the message's language hint only; the completion's target is
    bound on the completion itself, so a record past retention never costs the completion its target.
    """
    if not message_id:
        return None
    return await cache.get_conversations_manager().records.get_record(message_id)


async def _parked_unseen(parked: ConversationRecord, thread_id: str, target: TurnTarget) -> ThreadUnseen:
    """The unseen of ``thread_id``, the thread the completion is delivered on, for ``target``, as of the completion.

    A merge leaves ``parked`` on another thread. :func:`read_unseen` with no batch of its own
    and the parked record as the newest the completion answers: the target is handed what landed while its run was
    parked at its next turn. A failed read raises.
    """
    return await read_unseen(
        parked.route_name,
        thread_id,
        target=target,
        skip=frozenset(),
        after=(parked.created_at, parked.message_id),
    )


class CompletionTarget(NamedTuple):
    """Where a resumed answer is delivered: the route and the participant address it goes to."""

    route: ConversationRoute
    client_address: str


def asked_on_route(route_name: str, delivery: DeliveryAddress | None) -> bool:
    """Whether the run whose bound address is ``delivery`` runs for a turn that came in on ``route_name``.

    It compares the ORIGINATING route pinned at park time, never where the participant is answered now.
    """
    if delivery is None or delivery.tool != DELIVER_TOOL_COMPLETION_NAME:
        return False
    return (delivery.context or {})["route_name"] == route_name


async def resolve_completion_target(route_name: str, client_address: str) -> CompletionTarget:
    """Where the late reply of a run that answers ``client_address`` on ``route_name`` goes now.

    A linked person is one participant on all their channels, so the reply goes to where they LAST wrote from on
    their thread: the route and client_address of its newest record that is not a send record, from an address they
    hold now. Everyone else, and a linked person whose thread holds no such record, is answered at
    ``client_address`` itself. A route that is gone raises :class:`CompletionDeliveryError`.
    """
    manager = cache.get_conversations_manager()
    route = await _live_route(route_name)
    multichannel = await _multichannel_context(route, address=client_address, accountable=client_address)
    thread = await _resolve_thread(route, multichannel, client_address)
    if thread.person is None or person_id_of(thread.thread_id) is None:
        return CompletionTarget(route, client_address)
    newest = await newest_person_thread_record(manager.records, thread.person, thread.thread_id)
    if newest is None:
        return CompletionTarget(route, client_address)
    return CompletionTarget(await _live_route(newest.route_name), newest.client_address)


async def _live_route(route_name: str) -> ConversationRoute:
    """The route ``route_name``; :class:`CompletionDeliveryError` where it is gone."""
    route = await cache.get_conversations_manager().get_route(route_name)
    if route is None:
        raise CompletionDeliveryError(f"route {route_name!r} of a parked run's reply no longer exists")
    return route


async def _tool_mapping_routes(route_name: str, client_address: str) -> tuple[CompletionTarget, ConversationRoute]:
    """The delivery target and mapping route of a resumed tool outcome.

    The delivery target is where the participant is answered now (:func:`resolve_completion_target`). The
    mapping route is the ORIGINATING route ``route_name`` pinned at park time, not the delivery
    route — a linked person may have written from a different route since the park, whose
    reply_expr would map the terminal wrongly.
    """
    return await resolve_completion_target(route_name, client_address), await _live_route(route_name)


async def _resumed_tool_parts(
    result: Any,
    *,
    mapping_route: ConversationRoute,
    delivery_route: ConversationRoute,
    client_address: str,
    thread_id: str,
    locales: tuple[str, ...],
    target: TurnTarget,
    parked: ConversationRecord | None,
) -> list[AnswerPart] | None:
    """The ordered parts a resumed tool's successful ``result`` delivers, or ``None`` for a silent outcome.

    ``$turn`` is rebuilt from the originating record ``parked`` with the tool target's read of ``thread_id``
    (:func:`rebuild_late_reply_turn`, :func:`_parked_unseen`), null without a parked record, and ``result`` maps
    through ``mapping_route``'s reply_expr with the same ordered-parts shape a live tool turn
    delivers. A failed rebuild or mapping raises; :func:`_resumed_tool_failure` is its text.
    """
    turn = None
    if parked is not None:
        turn = await rebuild_late_reply_turn(
            parked,
            mapping_route,
            thread_id=thread_id,
            unseen=await _parked_unseen(parked, thread_id, target),
            delivery_route=delivery_route,
            client_address=client_address,
            locales=locales,
        )
    return _reply_parts(await _tool_reply(mapping_route, result, turn=turn, asks=[], parked=[]))


def _resumed_tool_failure(exc: Exception) -> str:
    """The failure text of a resumed tool result its ``$turn`` rebuild or its mapping refused."""
    return f"mapping the resumed tool result failed: {named_error_text(exc)}"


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
    inbound_locale: str | None,
    locales: tuple[str, ...],
    outcome: _ResolvedOutcome | _FailedOutcome | _SilentOutcome,
    target: TurnTarget,
    multichannel: bool,
) -> dict[str, str | None]:
    """Mint a completion's outcome as its record keyed by ``completion_id`` and hand it to delivery.

    The record carries the outcome fields a live turn's record carries (:func:`_outcome_fields` on
    the delivery ``route`` and who sent the turn): an answer, a designed silence, or a failure with
    its detail kept on the record and the line :func:`failure_line` owes. A designed silence and a
    failure owed no line (a turn the participant did not send, failed with no reply) send nothing —
    terminal ``silent`` on the channel door, a ``silent`` or ``error`` marker with no answer on the
    api door. Once the record is written, a
    failure is announced (:func:`announce_failed_turn`: the ERROR log for a failure owed no line, the
    ``conversations_turn_failed`` event for every failure). Every record but a terminal ``silent``
    one goes to the delivery machine.

    The media the answer names are claimed for the record around its write (:func:`write_answer`), as the principal the
    completion runs as: the identity captured where the turn parked.

    The record carries ``inbound_locale``, the language hint of the message the parked turn answered, and
    ``locales`` are the conversation's languages its line is drawn in.

    The record carries ``turn_message_id``, the originating turn's intake record id as bound on the
    completion (``None`` for a completion bound to no turn), and ``target``, the target the parked turn
    ran, as bound on the completion: it is
    that target's output delivered late, read as its own line at its next turn. It is not a turn —
    the parked turn is the target's completed turn — so it carries no ``unseen_pending`` and is never
    where a later turn's unseen read stops.

    ``multichannel`` (the delivery route's target has it on) masks a pairing code in what is stored.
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
        inbound_locale=inbound_locale,
        origin="operator",
        multichannel=multichannel,
        **_outcome_fields(
            route.door,
            outcome,
            route,
            participant_sent=participant_sent_turn(inbound_kind=inbound_kind, engine_originated=False),
            locales=locales,
            target_action=None,
            target=target,
            unseen_pending=None,
            multichannel=multichannel,
        ),
    )

    async def create(minted: ConversationRecord) -> None:
        await cache.get_conversations_manager().records.create_record(minted, route=route, refresh_mode=True)

    record = await write_answer(record, route, create, principal=acting_principal())
    await announce_failed_turn(record)
    if record.delivery_status is not DeliveryStatus.SILENT:
        spawn_delivery(completion_id)
    return {"message_id": completion_id}


async def deliver_tool_completion(
    thread_id: str | None,
    completion_id: str | None,
    result: Any = None,
    status: str | None = PARK_COMPLETION_FAILED,
    message_id: str | None = None,
    reply: str | None = None,
    *,
    route_name: str,
    client_address: str | None = None,
    inbound_kind: Literal["message", "event"],
    target_name: str,
) -> dict[str, str | None]:
    """Deliver a resumed TOOL route's deferred outcome into the conversation its participant is in when it arrives.

    The completion continuation the conversation door binds around a parked tool turn. When the
    parked tool's own resumer drives to a clean terminal out of band, the platform fires this by
    name with the bound context (the originating ``route_name``, the participant's ``client_address`` on it,
    ``message_id``, ``inbound_kind`` and ``target_name``) plus ``{thread_id, completion_id, result, status}``. It
    finds where that participant is answered now (:func:`resolve_completion_target`), maps
    the terminal ``result`` through the ORIGINATING route's ``reply_expr`` (the SAME
    mapping the live tool turn applied), mints the outcome as a record keyed by
    ``completion_id`` (:func:`_mint_completion`) and hands it to the SAME delivery machine a
    produced answer takes.

    ``status`` names the terminal outcome with the shared contract vocabulary
    (:func:`_terminal_kind`): :data:`PARK_COMPLETION_SUCCEEDED` maps ``result`` via
    ``reply_expr``; :data:`PARK_COMPLETION_WITHDRAWN` (the platform took the run down on purpose)
    delivers NOTHING — no record read, no participant placed, no mint, no send, no warning — and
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
    silent outcome: nothing is delivered, and its record is minted like every other outcome's, so
    the turn's outcome lands.

    ``route_name`` pins the ORIGINATING route the park started under, bound at park time. The
    reply is mapped through THAT route's ``reply_expr`` — not the route the thread's newest
    record happens to name. A linked multichannel person may write from a DIFFERENT route
    between the park and the resume, and its ``reply_expr`` (or absence of one) would map the
    tool's result wrongly; the pinned route keeps the mapping the one the parking turn owned.
    Delivery still lands where the person last wrote, so a
    channel-hopping person still receives the reply. Required: a fire without it fails on the call.

    ``client_address`` is the participant the parked turn answered. ``thread_id``, the thread the park ran
    on, comes with every fire and is not read: a link or an unlink since may have moved the participant off it.

    ``completion_id`` is the stable idempotency id of the resolved terminal: the delivery
    record is keyed by it, so a redelivered fire finds the record already committed and is a
    benign no-op (as far as the store makes it — the record write is a best-effort HSET, so this
    read-then-write is the caller-side dedupe, not a store-enforced uniqueness constraint).
    Returns ``{"message_id": completion_id}`` for the minted (or already minted) record. Generic:
    it knows nothing of the parking tool, only the route contract and its own bound context. A vanished
    originating route raises :class:`CompletionDeliveryError` loudly so the resumer's
    at-least-once seam retains and retries rather than dropping the outcome.

    The two halves of the fire's address are guarded differently ON PURPOSE. A missing ``completion_id`` RAISES: it
    is the idempotency key and nothing can guess a stable one, so delivering anyway would key every key-less fire
    onto ONE record — the second such terminal, from an unrelated park, would read the first as already delivered
    and vanish. A missing ``client_address`` DROPS (logged, ``{"message_id": None}``): nothing reverses a completion id
    to a participant, so the payload is permanently unroutable and raising the retriable error would only buy an
    unending retry storm against a fire no attempt can ever land. A participant on a route that is
    gone still raises — that one can come back (a route can be restored), so it is the resumer's to retry.

    ``message_id`` is the originating turn's intake record id, carried on the completion binding so a
    ``reply_expr`` rebuilds ``$turn`` from that record (:func:`_resumed_tool_parts`). ``inbound_kind`` is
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
    if not client_address:
        # A fire whose completion binding carried no address: nothing can route it and no retry
        # ever will, so it is dropped LOUDLY rather than raising the retriable delivery error.
        logger.error(
            "conversations: a tool park completion (%s) fired with no bound client_address; it carries no "
            "delivery address, so the resumed outcome cannot be routed and is dropped",
            completion_id,
        )
        return {"message_id": None}
    delivery, mapping_route = await _tool_mapping_routes(route_name, client_address)
    multichannel = await _multichannel_context(
        delivery.route, address=delivery.client_address, accountable=delivery.client_address
    )
    delivered_on = (await _resolve_thread(delivery.route, multichannel, delivery.client_address)).thread_id
    target: TurnTarget = ("tool", target_name)
    parked = await _parked_turn(message_id)
    inbound_locale = parked.inbound_locale if parked is not None else None
    locales = await standing_locales(
        delivery.route,
        thread_id=delivered_on,
        client_address=delivery.client_address,
        inbound_locale=inbound_locale,
    )
    outcome: _ResolvedOutcome | _FailedOutcome | _SilentOutcome
    if kind == "succeeded":
        try:
            parts = await _resumed_tool_parts(
                result,
                mapping_route=mapping_route,
                delivery_route=delivery.route,
                client_address=delivery.client_address,
                thread_id=delivered_on,
                locales=locales,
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
            outcome = _FailedOutcome(error=_resumed_tool_failure(exc), reply=None, failure_kind="reply_failed")
        else:
            # A resumed tool reply carries the same ordered-parts shape a live tool turn does
            # (null/blank → silent, a string → one message, an array → ordered messages).
            outcome = _SilentOutcome() if parts is None else _ResolvedOutcome(parts=parts)
    else:
        # A non-success terminal: the route carries no error mapping, so the record keeps the run's
        # detail and the line is the target's reply when the failure carries one, else what the
        # turn's sender is owed on the delivery route — never the raw internal detail.
        _announce_non_success(DELIVER_TOOL_COMPLETION_NAME, completion_id, status)
        outcome = _FailedOutcome(error=failed_outcome_detail(result), reply=reply, failure_kind="run_failed")
    return await _mint_completion(
        route=delivery.route,
        completion_id=completion_id,
        turn_message_id=message_id,
        thread_id=delivered_on,
        client_address=delivery.client_address,
        inbound_kind=inbound_kind,
        inbound_locale=inbound_locale,
        locales=locales,
        outcome=outcome,
        target=target,
        multichannel=multichannel is not None,
    )
