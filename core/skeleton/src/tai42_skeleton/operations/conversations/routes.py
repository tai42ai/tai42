"""Conversation-route CRUD doors and their body validators.

Create/upsert (target- and channel-exist + pass-role bind at the door, then the route write service),
read/list (secret withheld, the named connection read for the route's owner), delete (with
thread-index reclamation), and the single answer-record read.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from functools import partial
from typing import Any

from tai42_contract.connectors.models import CONNECTION_KIND
from tai42_contract.conversations import (
    ROUTE_KIND,
    ROUTE_NAME_RE,
    ChannelConversationRouteCreate,
    ConversationRoute,
    ConversationRouteBody,
    ConversationRouteCreateBody,
    OverlapPolicy,
    ReplyTexts,
    RouteReplyExpr,
    RouteStartExpr,
    door_channel,
)
from tai42_contract.interactions import DoorCancelExpr, DoorExtrasExpr, DoorResumeExpr
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import (
    LockRecords,
    OwnedKindRegistration,
    OwnershipAct,
    RecordOutOfReachError,
    RemovedRecords,
)
from tai42_contract.tools import RetryLevel, ToolRetry
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.conversations.managers.base_conversations_manager import DoorFlipRefusedError
from tai42_skeleton.conversations.route_connection import RouteConnectionRefusedError, read_route_connection
from tai42_skeleton.conversations.route_connection_referee import routes_naming_connections, tell_connection_gone
from tai42_skeleton.conversations.route_ownership import RouteOwnership
from tai42_skeleton.conversations.route_writes import (
    RouteAccountTakenError,
    RouteBindRefusedError,
    RouteWriteRefusedError,
    routed_identity,
    write_route,
)
from tai42_skeleton.conversations.target_validators import runs_model_call
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.completion_delivery import asked_on_route
from tai42_skeleton.media_formats.places import ConversionPlaceKind, ConversionPlaceRecord
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError, operation
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.errors import NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    USE_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
    upserted_ownership,
)
from tai42_skeleton.operations.reference_check import RegistryReference, assert_references_resolve
from tai42_skeleton.operations.response_models.conversations import (
    ConversationRecordView,
    ConversationRouteCreateResult,
    ConversationRouteListEnvelope,
    ConversationRouteViewBody,
    RouteRemoveResult,
)
from tai42_skeleton.ownership import acting_owns, check_act, owners_write, records_in_reach

from .backend import _record_not_found, _require_backend, _route_record
from .record_reach import reads_route, record_view
from .target_reference import assert_session_target_owned, conversation_target_reference

# The ``operations.conversations`` package instance THIS submodule belongs to, captured from
# ``sys.modules`` at import. A registry reload pops and re-imports the whole package, so each
# generation's submodules bind to their OWN package object here — a stale-but-orphaned handler
# then still reads (and a test still patches) the same generation it was built with. This is the
# package-alias test-double seam for ``get_conversations_manager``/``resolve_caller``/
# ``assert_runs_as_bindable``.
_pkg = sys.modules["tai42_skeleton.operations.conversations"]


async def _public_route_view(route: ConversationRoute) -> dict[str, Any]:
    """A stored row for a read response: its ``callback_secret`` stripped, the connection it names read."""
    data = route.model_dump(mode="json")
    data.pop("callback_secret", None)
    data["connection"] = await _connection_view(route)
    return data


async def _connection_view(route: ConversationRoute) -> dict[str, Any] | None:
    """The connection ``route`` names; why its owner cannot use it is read for a caller who owns the route alone."""
    if route.connection_id is None:
        return None
    view: dict[str, Any] = {"connection_id": route.connection_id, "account_identity": route.our_identity}
    if acting_owns(route):
        view["refusal"] = await _connection_refusal(route.connection_id, route.owner)
    return view


async def _connection_refusal(connection_id: str, owner: str) -> str | None:
    try:
        await read_route_connection(connection_id, owner)
    except RouteConnectionRefusedError as refusal:
        return refusal.text
    return None


def _validate_route_name(route_name: str) -> None:
    if not ROUTE_NAME_RE.fullmatch(route_name):
        raise BadRequestError(f"route_name must be a slug matching {ROUTE_NAME_RE.pattern!r}: {route_name!r}")


def _door_flip_refusal(refused: DoorFlipRefusedError) -> BadRequestError:
    """The operator-facing refusal for an edit that would change a route's door KIND while it holds threads.

    The two kinds (``api`` ↔ ``channel``) key their threads differently — an api thread names its
    owning caller principal in its own id, a channel thread names the medium's address — so the
    held threads cannot be re-keyed under the new kind. The flip is refused rather than
    half-applied, and refused by the write itself so a first message opening a thread cannot
    slip in behind a separate check. A change of channel keeps the kind and is written.
    """
    return BadRequestError(
        f"conversation route {refused.route_name!r} holds {refused.held} thread(s) opened on its "
        f"{refused.from_door!r} door and cannot be changed to {refused.to_door!r}: delete the route "
        "(which reclaims its threads) and create it again under the new door, or create the new door "
        "under a different route_name"
    )


@operation(
    summary="List conversation routes",
    tags=["conversations"],
    errors=[NotSupportedError],
    response_model=ConversationRouteListEnvelope,
)
async def list_conversation_routes() -> dict[str, Any]:
    """Every stored conversation route in the caller's reach, each with its ``callback_secret`` withheld.

    Returns ``{"items", "total", "unreadable"}``, where ``unreadable`` counts the indexed routes
    whose row was gone or unparseable. A route that names a connection carries it in ``connection``,
    with, on a route the caller owns, the reason its owner cannot use it now.
    """
    manager = _require_backend()
    routes, unreadable = await manager.list_routes()
    reached = await records_in_reach(routes.items())
    items = list(await asyncio.gather(*(_public_route_view(route) for _, route in reached)))
    return {"items": items, "total": len(items), "unreadable": unreadable}


@operation(
    summary="Get a conversation route",
    tags=["conversations"],
    errors=[BadRequestError, NotSupportedError, *USE_ERRORS],
    response_model=ConversationRouteViewBody,
)
async def get_conversation_route(route_name: str) -> dict[str, Any]:
    """One conversation route by name, with its ``callback_secret`` withheld, read through the one check.

    A route not in the caller's reach is a loud 404, a disabled one a sharee reads a 409; a
    name that is not a valid slug is a 400.
    """
    _validate_route_name(route_name)
    return await _public_route_view(await _route_in_reach(route_name))


@operation(
    summary="Share a conversation route",
    tags=["conversations"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_conversation_route(route_name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the route ``route_name`` with the principals named, or with ``*``, its owner's act."""
    _validate_route_name(route_name)
    return await share_record(
        ROUTE_KIND,
        route_name,
        share_with,
        read=lambda: _route_named(route_name),
        write=_rewrite_route,
    )


@operation(
    summary="Unshare a conversation route",
    tags=["conversations"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_conversation_route(route_name: str) -> SharedRecordView:
    """Return the route ``route_name`` to private, its owner's act."""
    _validate_route_name(route_name)
    return await share_record(ROUTE_KIND, route_name, None, read=lambda: _route_named(route_name), write=_rewrite_route)


async def _route_in_reach(route_name: str) -> ConversationRoute:
    """The route ``route_name``, read by the caller through the one check.

    A route not in the caller's reach, unknown or not, is the one 404; a disabled one a sharee reads a 409.
    """
    route = await _route_named(route_name)
    await check_act(route, OwnershipAct.READ, name=route_name)
    return route


async def _route_named(route_name: str) -> ConversationRoute:
    route = await _require_backend().get_route(route_name)
    if route is None:
        raise RecordOutOfReachError(ROUTE_KIND, route_name)
    return route


async def _ownership_named(route_name: str) -> RouteOwnership:
    ownership = await _require_backend().route_ownership(route_name)
    if ownership is None:
        raise RecordOutOfReachError(ROUTE_KIND, route_name)
    return ownership


async def _rewrite_route(route: ConversationRoute) -> None:
    if not await _require_backend().rewrite_route(route):
        raise RecordOutOfReachError(ROUTE_KIND, route.route_name)


async def _stored_routes() -> list[tuple[str, ConversationRoute]]:
    """Every stored route under its name; one whose row cannot be read raises.

    A deployment with no durable conversations backend stores no route (every route write is
    refused), so there are none there.
    """
    manager = _pkg.get_conversations_manager()
    if not manager.durable:
        return []
    routes, unreadable = await manager.list_routes()
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation route(s) could not be read")
    return list(routes.items())


def route_registration() -> OwnedKindRegistration:
    """The conversation route kind's ownership registration, over :func:`_stored_routes`."""

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        manager = _require_backend()
        leaving = records_to_remove(owner, names, await _stored_routes())
        for name in leaving:
            # One whose row is gone may still own its thread indexes, which nothing but its name finds.
            await _remove_route(name, manager)
        return list(leaving)

    async def rewrite(_name: str, as_read: ConversationRoute, route: ConversationRoute) -> None:
        # The secret that signs the route's callbacks is the former owner's.
        moved = route.owner != as_read.owner
        await _rewrite_route(route.model_copy(update={"callback_secret": None}) if moved else route)

    async def told(removed: RemovedRecords, _lock: LockRecords) -> None:
        # No route is written, so none is locked.
        if removed.kind.key != CONNECTION_KIND.key:
            return
        for connection_id, route in routes_naming_connections(dict(await _stored_routes()), removed.names):
            await tell_connection_gone(route, connection_id)

    return whole_store_registration(
        ROUTE_KIND,
        read_all=_stored_routes,
        rewrite=rewrite,
        remove_with_owner=remove_with_owner,
        told=told,
        share_route="/api/conversations/{route_name}/share",
    )


def route_place_kind() -> ConversionPlaceKind:
    """The conversation route as a kind of place: every route hands its files to its target."""
    return ConversionPlaceKind(
        kind=ROUTE_KIND,
        list_operation=list_conversation_routes,
        save_operation=create_conversation_route,
        save_name_argument="route_name",
        list_in_reach=_places_in_reach,
        write_lines=_write_lines,
    )


async def _places_in_reach() -> list[ConversionPlaceRecord]:
    return [await _place_record(route) for _, route in await records_in_reach(await _stored_routes())]


async def _write_lines(route_name: str, lines: Sequence[ConversionLine]) -> ConversionPlaceRecord:
    """Rewrite the stored route with ``lines``; its callback secret and its connection stay as they stand."""
    async with owners_write(ROUTE_KIND, route_name, OwnershipAct.EDIT, read=lambda: _route_named(route_name)) as route:
        written = route.model_copy(update={"conversions": list(lines)})
        await _rewrite_route(written)
    return await _place_record(written)


async def _place_record(route: ConversationRoute) -> ConversionPlaceRecord:
    """``route`` as a place, its target's kind ``model`` for a tool that starts a model call."""
    model_call = route.target_kind == "tool" and await runs_model_call(route.target_name)
    return ConversionPlaceRecord(
        name=route.route_name,
        ownership=route,
        conversions=route.conversions,
        target="model" if model_call else route.target_kind,
    )


@operation(
    summary="Create or replace a conversation route",
    tags=["conversations"],
    destructive=True,
    authority_changing=True,
    errors=[
        BadRequestError,
        ConflictError,
        NotFoundError,
        NotSupportedError,
        ValidationRejectedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=ConversationRouteCreateBody,
    response_model=ConversationRouteCreateResult,
)
async def create_conversation_route(
    route_name: str,
    door: str,
    target_kind: str,
    target_name: str,
    runs_as: str | None = None,
    start_expr: RouteStartExpr = None,
    cancel_expr: DoorCancelExpr = None,
    resume_expr: DoorResumeExpr = None,
    extras_expr: DoorExtrasExpr = None,
    reply_expr: RouteReplyExpr = None,
    initial_mode: str = "agent",
    connection_id: str | None = None,
    our_identity: str | None = None,
    callback_url: str | None = None,
    turns_per_hour_override: int | None = None,
    answer_retention_ttl_seconds: int | None = None,
    sync_wait_max_seconds: int | None = None,
    working_signal_max_seconds: float | None = None,
    max_outbound_chunks: int | None = None,
    pair_code_ttl_seconds: int | None = None,
    owed_greeting_ttl_seconds: int | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
    overlap: OverlapPolicy | None = None,
    conversions: list[ConversionLine] | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
) -> dict[str, Any]:
    """Create a conversation route from its flat parameters — an UPSERT (create AND edit path).

    ``initial_mode`` is the route's default control mode (``agent`` runs the turn, ``manual``
    suppresses it for an operator to answer) when a thread carries no per-thread override.

    ``target_name`` must merely EXIST — the agent template (``target_kind=agent``) or tool
    (``target_kind=tool``) — or, for ``target_kind=session``, name a session of the route's owner
    (``400 session <id> is not yours`` otherwise, at the create and at the owner's edit).
    The key's live grants bound the turn at fire. ``door`` is
    ``api:conversations-messages`` or a channel's ``channel:<name>`` door, which must name a channel
    a plugin registered on this deployment (400 otherwise). ``runs_as`` is
    the key the turn runs AS, under the write rule (required with access control on, refused
    with it off); the caller must be allowed to delegate it and it must be usable by a tokenless
    fire. Both are decided at this door BEFORE the route write service
    runs the route's own rules, so a refusal leaves any existing row untouched. The write service
    runs the target's bind check (a refusal is a 422 carrying its lines), then renders and
    compiles the programs set (``start_expr``/``cancel_expr``/``resume_expr``/``extras_expr``/
    ``reply_expr``), so an invalid one — or a text whose stored resource cannot be fetched, or
    that cannot be rendered — is refused at create, not at first message; an ``agent`` or
    ``session`` target carries ``start_expr`` and ``reply_expr`` alone (a ``cancel_expr``,
    ``resume_expr`` or ``extras_expr`` set on one is refused by the body's rule, 400). A
    route on a channel with a connector names one of that connector's connections in
    ``connection_id`` — the route owner's own or a shared one — and its ``our_identity`` is
    written from it; on any other channel the body gives ``our_identity``. The identity is stored
    canonicalized, and one another route of that channel holds is a 409. An edit that would change
    the door KIND (api ↔ channel) of a route already HOLDING threads is refused: the two
    kinds key their threads differently, so the held threads cannot be re-keyed under the new door.
    An ``api`` row that declares a ``callback_url`` has its ``callback_secret`` minted by the
    write and returned ONCE; a poll-only api row (no callback) mints none and reads its answers
    back from the poll door. A positive
    ``turns_per_hour_override`` runs this route's per-address buckets at that rate instead
    of the global ``per_address_turns_per_hour`` cap; ``None`` runs them at the global rate.
    ``answer_retention_ttl_seconds``, ``sync_wait_max_seconds``, ``working_signal_max_seconds``,
    ``max_outbound_chunks``, ``pair_code_ttl_seconds`` and ``owed_greeting_ttl_seconds`` are the
    route's own values over the installation's settings of the same names, ``None`` running the
    route at the installation's value.
    A ``reply_texts`` catalogue carries the route's own words for the replies a person reads that
    neither the agent nor the target wrote: by reply code, then by BCP 47 language tag, a text, or for
    a reply that counts its plural forms by CLDR category. The codes the ``door`` admits, each with its
    built-in text and the ``{token}`` marks its texts may carry, are listed at
    ``GET /api/conversation-reply-codes``; any other code or mark is refused. ``None``, an unset code or
    one holding none of the conversation's languages sends the built-in English text.
    A ``locale`` is the conversation's language of last resort, stored canonicalized: it is tried
    after the one the conversation's run stated, the person's stored one and the message's own hint.
    A route with none leaves a participant of unknown language the built-in English replies, even
    where its ``reply_texts`` hold an English text.
    An ``overlap`` policy governs how a running turn treats the newer participant messages that
    overlap it (learn/cancel/carry); ``None`` stores the default policy (continue/one/no window),
    which runs one turn per message and leaves the payload unchanged.
    ``conversions`` are the conversions of the files the route's turn hands on, one line per from-format
    (two of one are a 400); ``None`` stores an empty list, which converts nothing.
    ``retry`` is a tool target's choice, which each turn's call is made at.
    Returns ``{"created", "route_name", "route", "callback_secret"}``.
    """
    # Validate the whole body shape at the operation, not the edge: the MCP tool and a
    # direct call take these flat parameters and bypass the HTTP extractor. A ``None`` parameter
    # is an absent field, as in a body that omits it.
    given = {
        "route_name": route_name,
        "door": door,
        "target_kind": target_kind,
        "target_name": target_name,
        "start_expr": start_expr,
        "cancel_expr": cancel_expr,
        "resume_expr": resume_expr,
        "extras_expr": extras_expr,
        "reply_expr": reply_expr,
        "initial_mode": initial_mode,
        "runs_as": runs_as,
        "connection_id": connection_id,
        "our_identity": our_identity,
        "callback_url": callback_url,
        "turns_per_hour_override": turns_per_hour_override,
        "answer_retention_ttl_seconds": answer_retention_ttl_seconds,
        "sync_wait_max_seconds": sync_wait_max_seconds,
        "working_signal_max_seconds": working_signal_max_seconds,
        "max_outbound_chunks": max_outbound_chunks,
        "pair_code_ttl_seconds": pair_code_ttl_seconds,
        "owed_greeting_ttl_seconds": owed_greeting_ttl_seconds,
        "reply_texts": reply_texts,
        "locale": locale,
        "overlap": overlap,
        "conversions": conversions,
        "retry": retry,
    }
    create = validate_body(
        ConversationRouteCreateBody,
        {field: value for field, value in given.items() if value is not None},
        "conversation route",
    ).root

    manager = _require_backend()

    # The target and a channel row's channel must be served; the key's authority over the target
    # is not checked, the turn runs as the key.
    refs = conversation_target_reference("route target", create.target_kind, create.target_name)
    channel = door_channel(create.door)
    if channel is not None:
        refs.append(RegistryReference("route channel", channel, "channel"))
    await assert_references_resolve(refs)
    caller = await _pkg.resolve_caller()
    async with upserted_ownership(
        ROUTE_KIND, create.route_name, read=lambda: manager.route_ownership(create.route_name)
    ) as ownership:
        runs_as_fingerprint = await _pkg.assert_runs_as_bindable(
            caller, ROUTE_KIND.noun.one, create.runs_as, owner=ownership["owner"]
        )
        await assert_session_target_owned(create.target_kind, create.target_name, ownership["owner"])
        fields = {**create.model_dump(), **ownership, "runs_as_fingerprint": runs_as_fingerprint}
        if isinstance(create, ChannelConversationRouteCreate):
            try:
                fields["our_identity"] = await routed_identity(create, owner=ownership["owner"])
            except RouteWriteRefusedError as exc:
                raise BadRequestError(str(exc), extra=exc.extra) from exc
        route = ConversationRouteBody.model_validate(fields).root
        # The write service runs the route's save rules (bind check, lines, expressions, identity claim), mints
        # the callback secret and stores the row; each refusal keeps its own status here.
        with definition_door("conversation route"):
            try:
                result = await write_route(route, manager=manager)
            except RouteBindRefusedError as exc:
                raise ValidationRejectedError("\n".join(exc.lines)) from exc
            except RouteWriteRefusedError as exc:
                raise BadRequestError(f"invalid conversation route: {exc}", extra=exc.extra) from exc
            except RouteAccountTakenError as exc:
                raise ConflictError(str(exc), extra=exc.extra) from exc
            except DoorFlipRefusedError as refused:
                raise _door_flip_refusal(refused) from refused
    created, route, callback_secret = result.created, result.route, result.callback_secret
    return {
        "created": created,
        "route_name": route.route_name,
        "route": await _public_route_view(route),
        "callback_secret": callback_secret,
    }


@operation(
    summary="Read one conversation answer record",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=ConversationRecordView,
)
async def get_conversation_message(route_name: str, message_id: str) -> dict[str, Any]:
    """One conversation answer record by ``message_id`` under ``route_name``.

    The record is read by the route's readers, decided by the one check as the route's own read
    is (its owner, and its sharees while it is enabled), and on an api-door route by the
    principal the record's address names, a linked person's records included. The route's
    owner reads the whole record; every other reader the caller-safe projection, which
    withholds the internal detail of the route key's run. A pairing code the record masks is read
    as it was sent by the principal the record's address names, masked by every other reader.
    Anyone else, the route unknown or not, meets the one check's 404 whatever the id, and a
    sharee reading a disabled route its 409; to a reader, a missing record or one on another
    route is a 404.
    """
    _validate_route_name(route_name)
    route = await _route_named(route_name)
    record = await _route_record(_require_backend(), route_name, message_id)
    await reads_route(route, [] if record is None else [record.client_address])
    if record is None:
        raise _record_not_found(message_id)
    return record_view(record, route, delivers=True)


@operation(
    summary="Delete a conversation route",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=RouteRemoveResult,
)
async def delete_conversation_route(route_name: str) -> dict[str, Any]:
    """Delete a conversation route by name, its owner's act, along with the thread indexes it owned.

    Those indexes carry no TTL and the prune pass only walks LIVE routes, so a delete that
    left them behind would strand them unreachable forever; the answer records they name
    keep their own retention TTL and are not touched.

    The reclamation is RETRYABLE, because it can be interrupted (a socket timeout, a
    SIGTERM, a Redis blip) after the routing row is already gone: a name whose route index
    survives is one whose reclamation is still owed, so this door re-runs it and answers
    ``removed=false`` rather than the 404 that would leave those keys unnameable forever.
    Only a name that neither routes nor owes reclamation is the loud 404. A name that is not
    a valid slug is a 400. A standing route is its owner's to delete; a name whose row is gone
    and whose reclamation is owed is retried by any caller. Returns ``{"removed",
    "route_name"}``, where ``removed`` says whether THIS call removed the routing row.
    """
    _validate_route_name(route_name)
    manager = _require_backend()
    if await manager.route_ownership(route_name) is not None:
        async with owners_write(
            ROUTE_KIND,
            route_name,
            OwnershipAct.DELETE,
            read=lambda: _ownership_named(route_name),
        ):
            return await _delete_route(route_name, manager)
    return await _delete_route(route_name, manager)


async def _delete_route(route_name: str, manager: Any) -> dict[str, Any]:
    """The route's removal as its door answers it; a name that neither routes nor owes reclamation is a 404."""
    removed = await _remove_route(route_name, manager)
    if removed is None:
        raise NotFoundError(f"conversation route not found: {route_name!r}")
    return {"removed": removed, "route_name": route_name}


async def _remove_route(route_name: str, manager: Any) -> bool | None:
    """Cancel the route's parks, remove its row and reclaim its thread indexes; whether its row was there to remove.

    ``None`` for a name that neither routes nor owes reclamation.
    """
    store = manager.records
    # Cancel the async ``ask`` parks of the route's threads FIRST, while the routing row still stands: every
    # park of a route-keyed thread, and of a linked person's thread, which other routes share, those asked on
    # this route. Each cancel kills the park's whole run and delivers the run's single door terminal,
    # and that delivery resolves the park's thread back to its route+address — which only exists while
    # the row is present. Removing the row first would leave the kill's terminal delivery unable to
    # resolve the now-gone route (a ``CompletionDeliveryError``), failing the delete and stranding the
    # route's thread indexes. Cancelling first also stops the expiry reaper later firing a continuation
    # into a thread whose route is gone. Enumerated up front from the route thread index; idempotent,
    # so this door's own retry re-runs it cleanly.
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    for thread_id in await store.route_thread_ids(route_name):
        addressed = None if person_id_of(thread_id) is None else partial(asked_on_route, route_name)
        await cancel_parks_for_thread(thread_id, addressed=addressed, reason="route_deleted")
    removed = await manager.delete_route(route_name)
    if not removed and await store.count_route_threads(route_name) == 0:
        return None
    # Drop the thread indexes only after the routing row, never before: no further message can open a
    # thread on a name that no longer routes. A turn already IN FLIGHT still completes behind this,
    # which is why the create writes the thread indexes only while the row stands and the completion
    # write re-stamps the route index only while the thread's own index still holds members — either
    # one unguarded would re-create a pair nothing walks and no TTL expires.
    await store.drop_route_threads(route_name)
    return removed
