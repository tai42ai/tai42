"""The builtin conversation-door tools: a deployment self-calls its own keyless doors under the run's identity.

Two tools, one per platform door that runs its turn AS the ROUTE's own runs_as key, so an
in-process caller needs no key: the MESSAGE door (:func:`send_conversation_message`) and the
EVENT door (:func:`send_conversation_event`). Each is the in-process face of an HTTP door that
also serves external callers — a DISTINCT surface: the deployment self-submitting under its own
identity, with no HTTP request and no route key handed to the caller.

Each tool (a) refuses a run with no accountable execution identity, (b) applies the door route's
OWN authorization — ``authz.check`` over the door route's registered template, the same decision
the HTTP edge runs — and only then (c) calls the door in-process. The turn's authority stays the
route's runs_as key; the principal the run's execution identity acts as is only the accountable
principal the door records and, outside a deferred call, buckets on. The doors submit with no live client and no
sync wait, so a tool returns the accepted receipt at once and the turn's answer is delivered by the ROUTE's own
configured delivery.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from pydantic import StringConstraints
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.authz.check import check
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.conversations.turn.errors import UnauthenticatedApiCallerError
from tai42_skeleton.operations.registry import OperationMetadata


async def _never_connected() -> bool:
    """The client-connected probe an in-process caller presents.

    A self-call has no live socket, so the probe reads ``False`` always: the door never
    claims a finished turn's inline answer and returns its accepted receipt at once, and the
    answer is delivered by the route's own configured delivery (an api route's signed
    callback or its poll record, a channel-target event's channel).
    """
    return False


def _door_operation_metadata(handler: Callable[..., Awaitable[object]]) -> OperationMetadata:
    """The door route's operation metadata for the authz check, built from its live registration.

    The doors are custom routes, not operations, so no operation record exists to import: the
    registered template and method are read off the routes the committed generation serves by
    the handler's own registered name. ``authz.check`` then synthesizes the concrete path from
    that template plus ``{"route_name": ...}``, so the gate pins the SAME route the HTTP edge serves —
    never a path literal that could drift from the registered route.
    """
    name = handler.__name__
    matches = [meta for meta in route_registry.live_routes() if meta.name == name and not meta.mounted]
    if len(matches) != 1:
        raise RuntimeError(
            f"conversation door {name!r} does not resolve to exactly one registered route "
            f"({len(matches)} found); the door tool cannot authorize a route it cannot pin"
        )
    route = matches[0]
    method = next((served for served in route.methods if served != "HEAD"), None)
    if method is None:
        raise RuntimeError(f"conversation door route {route.path!r} declares no non-HEAD method to authorize")
    return OperationMetadata(
        name=route.name,
        func=handler,
        summary=route.summary,
        route_template=route.path,
        http_method=method,
    )


async def _authorize_door(route_name: str, handler: Callable[..., Awaitable[object]]) -> str:
    """Refuse a run with no accountable identity, apply the door route's gate, and return the principal to submit under.

    The principal is the bound execution identity's: the account it acts as (the deployment's own
    with access control off). The gate is ``authz.check`` over the door route's registered
    template — the SAME decision the HTTP edge applies before its handler runs (owner-attenuated
    effective scopes, the identity's jq conditions, the per-tag level, a deleted/narrowed
    principal): a miss raises :class:`~tai42_skeleton.operations.errors.PermissionDeniedError`
    and the door never runs. A run with no bound identity, or one acting as no principal (the
    platform-internal principal), carries no accountable principal and is refused as an
    unauthenticated caller before the check.
    """
    identity = get_execution_identity()
    principal = identity.principal if identity is not None else None
    if identity is None or principal is None:
        raise UnauthenticatedApiCallerError(
            f"conversation route {route_name!r} needs an accountable execution identity and this run has none bound"
        )
    await check(identity, _door_operation_metadata(handler), {"route_name": route_name})
    return principal


@tai42_app.tools.tool(tags={"conversations"})
async def send_conversation_message(
    route_name: str,
    external_user_id: str,
    text: str,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    form_tag: str | None = None,
    reply_to_message_id: Annotated[str, StringConstraints(pattern=r"\S")] | None = None,
) -> dict[str, str]:
    """Send a message to a conversation route from inside a run, under the deployment's own identity.

    The message enters ``route_name``'s conversation as a turn run AS the route's execution
    key — no key is handed to the run. The run's execution identity is the accountable
    principal the door records and, outside a deferred call, buckets on; the SAME authorization
    the HTTP door applies to an external sender is applied to this run before the door runs. The turn's answer is
    delivered by the route's own configured delivery (its signed callback or its poll
    record), never inline.

    Args:
        route_name: The api conversation route to send to.
        external_user_id: The caller's handle for the end user; it keys the thread and is the
            address the answer is delivered against.
        text: The message text (non-blank).
        params: Opaque caller-supplied entry parameters delivered to a tool target's payload
            under ``params``; the platform attaches no meaning and no trust.
        form: A structured participant submission riding with ``text``; opaque and untrusted.
        attachments: Structured media sent with ``text`` (image/document/video/audio).
        location: A geographic point shared with ``text``.
        locale: The end user's BCP 47 language tag (e.g. ``he-IL``), this message's hint of the
            conversation's language; ``None`` supplies none.
        form_tag: The caller-set opaque per-send form tag echoed back with ``form``; requires
            ``form`` and is bounded but never interpreted by the platform.
        reply_to_message_id: The platform ``message_id`` of a message this conversation
            delivered that this one replies to (a turn's answer, an operator's message, an event
            turn's answer, a session's reply, or a late answer of a paused run); the platform
            resolves the text delivered under it into the turn's ``reply_to``. ``None`` replies
            to none.

    Returns:
        The accepted receipt ``{"message_id", "thread_id"}``.

    Raises:
        UnauthenticatedApiCallerError: The run has no accountable execution identity bound
            under an enabled gate.
        PermissionDeniedError: The run's identity is not authorized to send to ``route_name``.
        ConversationRouteResolutionError: No api conversation route named ``route_name``.
        AddressRateLimitedError: The route's per-principal rate cap is exceeded, or, in a deferred call,
            the conversation's deferred-call cap.
    """
    from tai42_skeleton.conversations.turn.api_door import submit_api_message
    from tai42_skeleton.routers.conversations import send_conversation_message as _door

    principal = await _authorize_door(route_name, _door)
    result = await submit_api_message(
        route_name,
        external_user_id,
        text,
        principal,
        0,
        params=params,
        form=form,
        attachments=attachments,
        location=location,
        locale=locale,
        form_tag=form_tag,
        reply_to_message_id=reply_to_message_id,
        client_connected=_never_connected,
    )
    return {"message_id": result.message_id, "thread_id": result.thread_id}


@tai42_app.tools.tool(tags={"conversations"})
async def send_conversation_event(
    route_name: str,
    event: ConversationEvent,
    thread_id: str | None = None,
    address: str | None = None,
) -> dict[str, str]:
    """Deliver a structured event to an existing thread of a conversation route, under the deployment's own identity.

    The event enters an EXISTING thread of ``route_name`` as a turn of the route's target under
    the route's runs_as key — no key is handed to the run; on an agent or a session target it is
    an input of the thread's session. Address the thread
    by exactly one of ``thread_id`` or ``address``. The run's execution identity is the
    accountable principal the event records as its authorizer; the SAME authorization the
    HTTP event door applies is applied to this run before the door runs — an authorized
    writer may address any existing thread of the route. The event never mints a thread; its
    answer is delivered by the target route's own door.

    Args:
        route_name: The conversation route the target thread belongs to.
        event: The structured event (its ``event_id`` is the idempotency key).
        thread_id: The id of the existing thread to deliver to; give this OR ``address``. The
            event enters the conversation the thread stands for now.
        address: The client address of the existing thread to deliver to, as the route's thread
            listing shows it; give this OR ``thread_id``.

    Returns:
        The accepted receipt ``{"message_id", "thread_id"}``, ``thread_id`` the conversation the
        event entered; a redelivery of the same
        ``event.event_id`` returns the original turn's ``message_id`` and runs no second turn.

    Raises:
        UnauthenticatedApiCallerError: The run has no accountable execution identity bound
            under an enabled gate.
        PermissionDeniedError: The run's identity is not authorized to send to ``route_name``.
        ConversationRouteResolutionError: No conversation route named ``route_name``.
        ThreadNotFoundError: No such thread on the route (an event never mints a thread).
        AddressRateLimitedError: The route's per-principal rate cap is exceeded, or, in a deferred call,
            the conversation's deferred-call cap.
    """
    from tai42_skeleton.conversations.turn.event_door import submit_event
    from tai42_skeleton.routers.conversations import send_conversation_event as _door

    principal = await _authorize_door(route_name, _door)
    submission = ConversationEventSubmission(event=event, thread_id=thread_id, address=address, wait_seconds=0)
    result = await submit_event(route_name, submission, principal, client_connected=_never_connected)
    return {"message_id": result.message_id, "thread_id": result.thread_id}
