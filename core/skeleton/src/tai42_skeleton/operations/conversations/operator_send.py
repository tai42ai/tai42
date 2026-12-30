"""The operator send door.

Resolve the conversation and the send target of a thread the route lists, validate the optional
rich-send parts, and deliver a by-hand message as the route identity.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from tai42_contract.channels import ChannelTemplate, Option, OptionSection
from tai42_contract.conversations import AnswerPart, ConversationRoute, Person
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.person_thread import newest_person_thread_record
from tai42_skeleton.conversations.thread_ids import RouteThreadId, parse_thread_id
from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.response_models.conversations import ThreadMessageAck

from .backend import _require_backend, _require_route, _thread_not_found
from .listed_thread import _conversation_of
from .models import ThreadMessageSend
from .routes import _validate_route_name

if TYPE_CHECKING:
    from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager as _Manager


# The ``operations.conversations`` package instance THIS submodule belongs to, captured from
# ``sys.modules`` at import. A registry reload pops and re-imports the whole package, so each
# generation's submodules bind to their OWN package object here — a stale-but-orphaned handler
# then still reads (and a test still patches) the same generation it was built with. This is the
# package-alias test-double seam for ``get_conversations_manager``/``resolve_caller``/
# ``assert_runs_as_bindable``.
_pkg = sys.modules["tai42_skeleton.operations.conversations"]


def _route_keyed_target(thread_id: str, client_address: str, address: str | None) -> str:
    """The address an operator send into the route-keyed thread ``thread_id`` targets: the one its id embeds.

    An explicit ``address`` must equal it.
    """
    if address is not None and address != canonical_address(client_address):
        raise BadRequestError(f"address {address!r} is not the address of thread {thread_id!r}")
    return client_address


async def _person_target(
    manager: _Manager,
    named_route: ConversationRoute,
    person: Person,
    address: str | None,
    *thread_ids: str,
) -> tuple[str, str]:
    """The ``(route_name, client_address)`` an operator send into ``person``'s own thread targets.

    An explicit ``address`` must be one of the person's addresses (else a loud 400), and it is written from the
    named route when it wrote under it, else from the address's own first route. With no explicit address the target
    is where the person last wrote from, by the first of ``thread_ids`` that shows it; where none does, a loud 400
    asks for an explicit address.
    """
    if address is not None:
        rows = [row for row in person.addresses if row.address == address]
        if not rows:
            raise BadRequestError(f"address {address!r} is not one of the thread's person addresses")
        if any(named_route.route_name in row.routes for row in rows):
            return named_route.route_name, address
        return min(rows[0].routes), address
    record = await newest_person_thread_record(manager.records, person, *thread_ids)
    if record is None:
        raise BadRequestError(
            f"thread {thread_ids[-1]!r} holds no record to infer a send address from; pass an explicit address"
        )
    return record.route_name, record.client_address


async def _resolve_operator_target(
    manager: _Manager,
    named_route: ConversationRoute,
    thread_id: str,
    address: str | None,
) -> tuple[ConversationRoute, str, str]:
    """The ``(target route, conversation thread, client_address)`` an operator message is built and delivered against.

    The conversation is the one ``thread_id`` stands for now. A route-keyed one targets the named route and its
    embedded address; a linked person's own the address's (or their last message's) route — looked up live, so a
    deleted route is a loud 404 rather than a send with a stale identity. ``address``, when given, is already
    canonicalized by the caller — the only place a MALFORMED address maps to a 400 —
    so a ``ValueError`` from a store read here is server-side corruption, not a client error.
    """
    conversation = await _conversation_of(named_route, thread_id)
    written_in = parse_thread_id(conversation.thread_id)
    if isinstance(written_in, RouteThreadId):
        embedded = _route_keyed_target(conversation.thread_id, written_in.client_address, address)
        return named_route, conversation.thread_id, embedded
    person = conversation.person
    if person is None or (named_route.target_kind, named_route.target_name) != (person.target_kind, person.target_name):
        raise _thread_not_found(thread_id)
    route_name, client_address = await _person_target(
        manager, named_route, person, address, conversation.thread_id, thread_id
    )
    target_route = named_route if route_name == named_route.route_name else await manager.get_route(route_name)
    if target_route is None:
        raise NotFoundError(f"conversation route not found: {route_name!r}")
    return target_route, conversation.thread_id, client_address


@operation(
    summary="Send an operator message into a conversation thread",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError, UnavailableError],
    request_model=ThreadMessageSend,
    response_model=ThreadMessageAck,
)
async def send_conversation_thread_message(
    route_name: str,
    thread_id: str,
    text: str,
    address: str | None = None,
    media: list[dict[str, Any]] | None = None,
    options: list[dict[str, Any]] | None = None,
    # Appended after the earlier rich fields so their positional slots are unchanged —
    # the release API gate treats a moved positional parameter as breaking.
    template: dict[str, Any] | None = None,
    schema: dict[str, Any] | None = None,
    location: dict[str, Any] | None = None,
    sections: list[dict[str, Any]] | None = None,
    header: dict[str, Any] | None = None,
    footer: str | None = None,
    time_zone: str | None = None,
) -> dict[str, Any]:
    """Send a message BY HAND into ``thread_id`` on ``route_name`` as the route identity.

    ``thread_id`` is any thread the route lists, and the message lands in the conversation it stands
    for now: the person's once a link gathered the thread's address into one, the survivor's once a
    link absorbed its person, the one address's once an unlink left the person no other.

    Returns ``{"message_id", "thread_id"}``, ``thread_id`` that conversation. No turn runs: the message
    is stored already ``answered`` and delivered through the same machine a produced answer takes.

    ``media`` (a list of ``{"kind", "url", "caption"?, "filename"?}`` display items),
    ``location`` (a shared map pin ``{"latitude", "longitude", "name"?, "address"?}``),
    ``template`` (a pre-approved out-of-window template ``{"name", "language", "parameters"?}`` —
    ``parameters`` is the channel-owned opaque runtime-argument object), ``options`` (a list of
    FLAT tappable option objects —
    each a ``{"kind": "reply", "text"}`` reply or a ``{"kind": "link", "label", "url"}`` link
    action), ``sections`` (the SECTIONED tappable-options alternative — titled groups of reply
    rows), ``header``/``footer`` (a media header / trailing line composing an interactive
    message) and ``schema`` (an ask-less form's
    answer schema — the channel renders ``text`` as the form's prompt, and the participant's
    submission enters the conversation as an ordinary inbound message; ``time_zone`` rides it: the
    IANA zone of the people the form is sent to, which its dates and times are read in) are OPTIONAL
    richer-send forms — FULL parity with the turn answer path's ``AnswerPart`` vocabulary —
    delivered ALONGSIDE ``text`` — the message is then stored and delivered as one rich
    part, exactly as a produced rich answer is, including the delivery machine's capability
    gate (a channel that does not advertise the matching ``supports_*_notifications`` flag
    never receives the part; the record fails loudly instead of the field dropping). A
    contract-invalid value (an empty list/dict, an over-cap value, or a combination the shared
    composition matrix refuses — ``options`` XOR ``sections``, ``schema`` excludes both,
    ``header``/``footer`` require a choice surface, ``template`` standalone) is a loud 400;
    omit them all for a plain text send.

    A ``media`` or ``header`` whose url is a served reference of this deployment names a media of
    the platform: a pending upload of the caller becomes the sent message's, and an id that is
    unknown, expired or another's pending upload is a 400 with nothing written or sent.

    Allowed in either mode and it never flips the mode. Blank ``text`` is a loud 400, and a
    present-but-blank ``address`` is a 400. A route-keyed id must carry the route's
    ``bridge:{route_name}:`` prefix (400 otherwise), a person thread must be on the named route and
    so must its conversation (404 otherwise). ``address`` picks the send target in a LINKED person's
    conversation — it must be one of the person's addresses (400 otherwise), and the message leaves
    from the named route whenever that address wrote on it, else from the address's own first route;
    with no ``address`` the target is where the person last wrote from, and a conversation that does
    not show it is a 400. The send writes the transcript only: a tool target reads the message at its next turn,
    in that turn's ``turn.unseen``; an agent or session target's session is handed it as an
    ``assistant`` line before its next turn on the thread, once.
    The send takes the thread's per-thread FIFO, so it waits behind an in-flight turn and
    never interleaves it; a full queue is a loud, retriable 503. As a live-caller sync door the
    wait to acquire the slot is bounded by ``sync_door_wait_seconds``: a wait past it — behind a
    turn possibly HITL-paused on another worker — is the loud, retriable 503 ``ThreadBusyError``
    rather than a block past the proxy timeout.

    Caller authority is the door's grantable ``write`` action — the same write grant that
    forgets threads — and the record names the calling operator. An unauthenticated caller
    (access control disabled or unbound) is a loud 501, since an operator action must be
    attributable.
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    if not text.strip():
        raise BadRequestError("text must be a non-blank message to send")
    # Validate the rich fields up front, so a bad value is a clean 400 here rather than a 500
    # from deep in the send. The AnswerPart the send will build applies every contract check
    # (empty list/dict, over-cap, and the shared composition matrix — options XOR sections,
    # schema excludes both, header/footer require a choice surface, template standalone).
    media_items: list[MediaItem] | None = None
    template_item: ChannelTemplate | None = None
    option_items: list[Option] | None = None
    location_item: LocationElement | None = None
    section_items: list[OptionSection] | None = None
    header_item: MediaItem | None = None
    if (
        media is not None
        or template is not None
        or options is not None
        or schema is not None
        or location is not None
        or sections is not None
        or header is not None
        or footer is not None
        or time_zone is not None
    ):
        part = validate_body(
            AnswerPart,
            {
                "message": text,
                "media": media,
                "template": template,
                "options": options,
                "location": location,
                "sections": sections,
                "header": header,
                "footer": footer,
                "schema": schema,
                "time_zone": time_zone,
            },
            "rich-send fields",
        )
        media_items, template_item, option_items = part.media, part.template, part.options
        location_item, section_items, header_item = part.location, part.sections, part.header
    manager = _require_backend()
    named_route = await _require_route(manager, route_name)
    caller = await _pkg.resolve_caller()
    operator_principal = caller.principal
    if not (operator_principal and operator_principal.strip()):
        raise NotSupportedError(
            "an operator send needs an authenticated caller principal to attribute the message to, and this "
            "deployment resolved none; enable access control"
        )
    if address is not None:
        try:
            address = canonical_address(address)
        except ValueError as exc:
            raise BadRequestError(f"invalid address: {exc}") from exc
    target_route, conversation_thread_id, client_address = await _resolve_operator_target(
        manager, named_route, thread_id, address
    )
    from tai42_skeleton.conversations.turn import operator_send

    message_id = await operator_send(
        route=target_route,
        thread_id=conversation_thread_id,
        client_address=client_address,
        text=text,
        operator_principal=operator_principal,
        media=media_items,
        template=template_item,
        options=option_items,
        location=location_item,
        sections=section_items,
        header=header_item,
        footer=footer,
        schema=schema,
        time_zone=time_zone,
    )
    return {"message_id": message_id, "thread_id": conversation_thread_id}
