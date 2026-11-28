"""Conversation-route CRUD doors and their body validators.

Create/upsert (target- and channel-exist + pass-role bind at the door, then the route write service),
read/list (secret withheld), delete (with thread-index reclamation), and the single
answer-record read.
"""

from __future__ import annotations

import sys
from typing import Any

from tai42_contract.conversations import (
    ROUTE_NAME_RE,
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

from tai42_skeleton.conversations.managers.base_conversations_manager import DoorFlipRefusedError
from tai42_skeleton.conversations.route_writes import RouteBindRefusedError, write_route
from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.errors import ForbiddenError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations.reference_check import RegistryReference, assert_references_resolve
from tai42_skeleton.operations.response_models.conversations import (
    ConversationRecordView,
    ConversationRouteCreateResult,
    ConversationRouteListEnvelope,
    ConversationRouteViewBody,
    RouteRemoveResult,
)

from .backend import _require_backend
from .target_reference import conversation_target_reference

# The ``operations.conversations`` package instance THIS submodule belongs to, captured from
# ``sys.modules`` at import. A registry reload pops and re-imports the whole package, so each
# generation's submodules bind to their OWN package object here — a stale-but-orphaned handler
# then still reads (and a test still patches) the same generation it was built with. This is the
# package-alias test-double seam for ``get_conversations_manager``/``resolve_caller``/
# ``assert_execution_key_bindable``.
_pkg = sys.modules["tai42_skeleton.operations.conversations"]


def _public_route_view(route: ConversationRoute) -> dict[str, Any]:
    """A stored row for a read response, its ``callback_secret`` stripped."""
    data = route.model_dump(mode="json")
    data.pop("callback_secret", None)
    return data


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
    """Every stored conversation route, each with its ``callback_secret`` withheld.

    Returns ``{"items", "total", "unreadable"}``, where ``unreadable`` counts the indexed routes
    whose row was gone or unparseable.
    """
    manager = _require_backend()
    routes, unreadable = await manager.list_routes()
    items = [_public_route_view(route) for route in routes.values()]
    return {"items": items, "total": len(items), "unreadable": unreadable}


@operation(
    summary="Get a conversation route",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=ConversationRouteViewBody,
)
async def get_conversation_route(route_name: str) -> dict[str, Any]:
    """One conversation route by name, with its ``callback_secret`` withheld.

    An unknown name is a loud 404; a name that is not a valid slug is a 400.
    """
    _validate_route_name(route_name)
    manager = _require_backend()
    route = await manager.get_route(route_name)
    if route is None:
        raise NotFoundError(f"conversation route not found: {route_name!r}")
    return _public_route_view(route)


@operation(
    summary="Create or replace a conversation route",
    tags=["conversations"],
    destructive=True,
    authority_changing=True,
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError, ValidationRejectedError],
    request_model=ConversationRouteCreateBody,
    response_model=ConversationRouteCreateResult,
)
async def create_conversation_route(
    route_name: str,
    door: str,
    target_kind: str,
    target_name: str,
    execution_key: str,
    start_expr: RouteStartExpr = None,
    cancel_expr: DoorCancelExpr = None,
    resume_expr: DoorResumeExpr = None,
    extras_expr: DoorExtrasExpr = None,
    reply_expr: RouteReplyExpr = None,
    initial_mode: str = "agent",
    our_identity: str | None = None,
    callback_url: str | None = None,
    turns_per_hour_override: int | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
    overlap: OverlapPolicy | None = None,
) -> dict[str, Any]:
    """Create a conversation route from its flat parameters — an UPSERT (create AND edit path).

    ``initial_mode`` is the route's default control mode (``agent`` runs the turn, ``manual``
    suppresses it for an operator to answer) when a thread carries no per-thread override.

    ``target_name`` must merely EXIST — the agent (``target_kind=agent``) or tool
    (``target_kind=tool``); a ``session`` target is refused (501): this deployment serves none.
    The key's live grants bound the turn at fire. ``door`` is
    ``api:conversations-messages`` or a channel's ``channel:<name>`` door, which must name a channel
    a plugin registered on this deployment (400 otherwise). ``execution_key`` is
    the api-key identity the turn runs AS; the caller must be allowed to delegate it and it must
    be usable by a tokenless fire. Both are decided at this door BEFORE the route write service
    runs the route's own rules, so a refusal leaves any existing row untouched. The write service
    runs the target's bind check (a refusal is a 422 carrying its lines), then renders and
    compiles the door jqs (``start_expr``/``cancel_expr``/``resume_expr``/``extras_expr``) and
    ``reply_expr``, so an invalid one — or a text whose stored resource cannot be fetched, or
    that cannot be rendered — is refused at create, not at first message. A
    channel row's ``our_identity`` is stored canonicalized and must not already be routed
    on that channel. An edit that would change the door KIND (api ↔ channel) of a route already
    HOLDING threads is refused: the two kinds key their threads differently, so the held threads
    cannot be re-keyed under the new door.
    An ``api`` row that declares a ``callback_url`` has its ``callback_secret`` minted by the
    write and returned ONCE; a poll-only api row (no callback) mints none and reads its answers
    back from the poll door. A positive
    ``turns_per_hour_override`` runs this route's per-address buckets at that rate instead
    of the global ``per_address_turns_per_hour`` cap; ``None`` runs them at the global rate.
    A ``reply_texts`` catalogue carries the route's own words for the platform's fixed
    participant replies (a failed turn, the slow-down line, the pairing replies, the inbound
    refusal notices), in the line's language; ``None`` or an unset member sends the built-in
    English reply.
    A ``locale`` is the operator-declared default language templated reply parts render in when
    a turn supplies none; it is the last fallback under a per-turn or stored-contact locale and
    is stored canonicalized. ``None`` declares no route default (bare/English).
    An ``overlap`` policy governs how a running turn treats the newer participant messages that
    overlap it (learn/cancel/carry); ``None`` stores the default policy (continue/one/no window),
    which runs one turn per message and leaves the payload unchanged.
    Returns ``{"created", "route_name", "route", "callback_secret"}``.
    """
    # Validate the whole body shape at the operation, not the edge: the MCP tool and a
    # direct call take these flat parameters and bypass the HTTP extractor.
    try:
        create = ConversationRouteCreateBody.model_validate(
            {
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
                "execution_key": execution_key,
                "our_identity": our_identity,
                "callback_url": callback_url,
                "turns_per_hour_override": turns_per_hour_override,
                "reply_texts": reply_texts,
                "locale": locale,
                "overlap": overlap if overlap is not None else OverlapPolicy(),
            }
        ).root
    except ValueError as exc:
        raise BadRequestError(f"invalid conversation route: {exc}") from exc

    manager = _require_backend()

    # The target and a channel row's channel must be served; the key's authority over the target
    # is not checked, the turn runs as the key.
    refs = [conversation_target_reference("route target", create.target_kind, create.target_name)]
    channel = door_channel(create.door)
    if channel is not None:
        refs.append(RegistryReference("route channel", channel, "channel"))
    await assert_references_resolve(refs)
    execution_key_fingerprint = await _pkg.assert_execution_key_bindable(
        await _pkg.resolve_caller(), create.execution_key
    )
    route = ConversationRouteBody.model_validate(
        {**create.model_dump(), "execution_key_fingerprint": execution_key_fingerprint}
    ).root
    # The write service runs the route's save rules (bind check, expressions, identity claim), mints
    # the callback secret and stores the row; each refusal keeps its own status here.
    with definition_door("conversation route"):
        try:
            result = await write_route(route, manager=manager)
        except RouteBindRefusedError as exc:
            raise ValidationRejectedError("\n".join(exc.lines)) from exc
        except DoorFlipRefusedError as refused:
            raise _door_flip_refusal(refused) from refused
    created, route, callback_secret = result.created, result.route, result.callback_secret
    return {
        "created": created,
        "route_name": route.route_name,
        "route": _public_route_view(route),
        "callback_secret": callback_secret,
    }


@operation(
    summary="Read one conversation answer record",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=ConversationRecordView,
)
async def get_conversation_message(route_name: str, message_id: str) -> dict[str, Any]:
    """One conversation answer record by ``message_id`` under ``route_name``.

    A missing record or one on another route is a 404. An admin reads the whole record; a
    non-admin reads the caller-safe projection, which withholds the internal detail of the
    route key's run.
    """
    _validate_route_name(route_name)
    record = await _require_backend().records.get_record(message_id)
    if record is None or record.route_name != route_name:
        raise NotFoundError(f"conversation record not found: {message_id!r}")
    caller = await _pkg.resolve_caller()
    if caller.is_admin:
        return record.view()
    return record.caller_view()


@operation(
    summary="Delete a conversation route",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=RouteRemoveResult,
)
async def delete_conversation_route(route_name: str) -> dict[str, Any]:
    """Delete a conversation route by name, along with the thread indexes it owned.

    Those indexes carry no TTL and the prune pass only walks LIVE routes, so a delete that
    left them behind would strand them unreachable forever; the answer records they name
    keep their own retention TTL and are not touched.

    The reclamation is RETRYABLE, because it can be interrupted (a socket timeout, a
    SIGTERM, a Redis blip) after the routing row is already gone: a name whose route index
    survives is one whose reclamation is still owed, so this door re-runs it and answers
    ``removed=false`` rather than the 404 that would leave those keys unnameable forever.
    Only a name that neither routes nor owes reclamation is the loud 404. A name that is not
    a valid slug is a 400. Returns ``{"removed", "route_name"}``, where ``removed`` says
    whether THIS call removed the routing row.
    """
    _validate_route_name(route_name)
    manager = _require_backend()
    store = manager.records
    # Cancel every async ``ask`` parked on each of the route's threads FIRST, while the routing row
    # still stands. Each cancel kills the park's whole run and delivers the run's single door terminal,
    # and that delivery resolves the park's thread back to its route+address — which only exists while
    # the row is present. Removing the row first would leave the kill's terminal delivery unable to
    # resolve the now-gone route (a ``CompletionDeliveryError``), failing the delete and stranding the
    # route's thread indexes. Cancelling first also stops the expiry reaper later firing a continuation
    # into a thread whose route is gone. Enumerated up front from the route thread index; idempotent,
    # so this door's own retry re-runs it cleanly.
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    for thread_id in await store.route_thread_ids(route_name):
        await cancel_parks_for_thread(thread_id, reason="route_deleted")
    removed = await manager.delete_route(route_name)
    if not removed and await store.count_route_threads(route_name) == 0:
        raise NotFoundError(f"conversation route not found: {route_name!r}")
    # Drop the thread indexes only after the routing row, never before: no further message can open a
    # thread on a name that no longer routes. A turn already IN FLIGHT still completes behind this,
    # which is why the create writes the thread indexes only while the row stands and the completion
    # write re-stamps the route index only while the thread's own index still holds members — either
    # one unguarded would re-create a pair nothing walks and no TTL expires.
    await store.drop_route_threads(route_name)
    return {"removed": removed, "route_name": route_name}
