"""The conversation-route write service: the save rules every route write runs, the door's and the restore's.

The route's caller rules (the target's existence on the live registries, the caller's authority to
delegate the runs_as key) stay at the door that has a caller; this service judges the route
itself. The door proves each stored file an expression names as the writer's use and renders and
compiles every expression that loads a stored file; the restore asks only the records and renders
none of those; both compile the expressions that load no stored file.
Its refusals are typed so each caller classifies them by exact type:
:class:`RouteBindRefusedError` (the target cannot bind the route), :class:`RouteWriteRefusedError`
(conversion lines whose form is wrong, an expression the jq compile check refuses, a reply its door
does not admit or could not draw, an ``our_identity`` that is not an address, a connection the route
may not name), :class:`RouteAccountTakenError` (another route answers for the account), and
:class:`DoorFlipRefusedError` from the store's own write. Anything else is not a refusal of the route
and propagates.

A route on a channel whose accounts are connections of a connector names its connection, and its
``our_identity`` is that connection's account identity, taken anew at each write; on any other channel
the route's own body gives ``our_identity``. The connection must be the route owner's own or a shared
one; its state is not read.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from tai42_contract.app import tai42_app
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ChannelConversationRouteCreate,
    ConversationRoute,
    conversation_door_kind,
    door_channel,
)
from tai42_contract.template import TemplatedText
from tai42_kit.template.stored_names import reads_stored_text

from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection
from tai42_skeleton.conversations.address import answers_for, canonical_address
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.reply_texts import admitted_reply_texts
from tai42_skeleton.conversations.target_validators import active_target_candidate_body, target_bind_refusal_lines
from tai42_skeleton.media_formats.lines import ConversionLinesRefusedError, check_lines
from tai42_skeleton.storage.references import assert_templates_recorded, assert_templates_usable
from tai42_skeleton.template.expression_check import ExpressionRefusedError, assert_expression_compiles
from tai42_skeleton.template.stored_refs import route_template_refs

# The named jq variables each expression may read, declared at compilation so an author
# referencing one passes (jq resolves ``$name`` references at compile). The four door jqs read the
# run's parked interactions as ``$parked``; ``reply_expr`` additionally reads the turn ids/subject
# as ``$turn`` and the caller ask entries as ``$asks``.
_DOOR_EXPR_VARIABLES = ("parked",)
_REPLY_EXPR_VARIABLES = ("asks", "parked", "turn")


#: The member of a channel route's body that gives its account.
AccountField = Literal["connection_id", "our_identity"]


class RouteBindRefusedError(Exception):
    """A route whose target cannot bind it: the platform's and the target owner's refusal lines."""

    def __init__(self, route_name: str, lines: Sequence[str]) -> None:
        """Record the refused route and the refusal lines, joined into the message."""
        self.route_name = route_name
        self.lines = tuple(lines)
        super().__init__("; ".join(self.lines))


class RouteWriteRefusedError(ValueError):
    """A route the write refuses for its own content: its lines, an expression, a reply text, identity or connection.

    ``extra`` names the refused ``field`` where the refusal is about the route's account.
    """

    def __init__(self, message: str, *, field: AccountField | None = None) -> None:
        """Build the refusal ``message``, about ``field`` where one is given."""
        super().__init__(message)
        self.extra: dict[str, object] = {} if field is None else {"field": field}


class RouteAccountTakenError(Exception):
    """A channel route whose account another route of the channel answers for, whoever owns the two.

    ``extra`` names the ``field`` that gives the account.
    """

    def __init__(self, account: str, route_name: str, *, field: AccountField) -> None:
        """Record the ``account`` and the route that holds it, joined into the message, and the ``field``."""
        self.account = account
        self.route_name = route_name
        self.extra: dict[str, object] = {"field": field}
        super().__init__(f"{account} is routed by {route_name}")


@dataclass(frozen=True)
class RouteWriteResult:
    """The outcome of a route write: whether the row was new, the row as stored, and its once-shown secret."""

    created: bool
    route: ConversationRoute
    callback_secret: str | None


async def _assert_bindable(route: ConversationRoute) -> None:
    """Run the route bind check against the target's active body, refusing a route its target cannot bind.

    The platform's own rules (an asking agent a ``tool`` target runs needs a reply/resume path)
    plus the one validator the target's owner registered. A target the live registry does not know
    resolves to itself, so a route whose target is registered later is judged by those rules alone.
    """
    candidate = await active_target_candidate_body(route.target_kind, route.target_name)
    lines = await target_bind_refusal_lines(route, candidate)
    if lines:
        raise RouteBindRefusedError(route.route_name, lines)


def _route_exprs(route: ConversationRoute) -> list[tuple[str, TemplatedText, tuple[str, ...]]]:
    """The route's expressions that are set, each with its field and the jq variables it may read."""
    exprs = (
        ("start_expr", route.start_expr, _DOOR_EXPR_VARIABLES),
        ("cancel_expr", route.cancel_expr, _DOOR_EXPR_VARIABLES),
        ("resume_expr", route.resume_expr, _DOOR_EXPR_VARIABLES),
        ("extras_expr", route.extras_expr, _DOOR_EXPR_VARIABLES),
        ("reply_expr", route.reply_expr, _REPLY_EXPR_VARIABLES),
    )
    return [(field, text, variables) for field, text, variables in exprs if text is not None]


async def _assert_expr_compiles(owner: str, field: str, text: TemplatedText, variables: tuple[str, ...]) -> None:
    """Refuse the route whose expression ``text`` does not render or compile (:func:`assert_expression_compiles`)."""
    try:
        await assert_expression_compiles(field, text, owner=owner, variables=variables)
    except ExpressionRefusedError as exc:
        raise RouteWriteRefusedError(str(exc)) from exc


async def _assert_stored_exprs_compile(route: ConversationRoute) -> None:
    """Render and compile each expression that reads a stored file (by id, or by an inline body that loads one)."""
    for field, text, variables in _route_exprs(route):
        if reads_stored_text(text):
            await _assert_expr_compiles(route.owner, field, text, variables)


async def _assert_inline_exprs_compile(route: ConversationRoute) -> None:
    """Render and compile each expression the row carries whole, loading no stored file by any name."""
    for field, text, variables in _route_exprs(route):
        if not reads_stored_text(text):
            await _assert_expr_compiles(route.owner, field, text, variables)


def channel_connector_id(channel: str) -> str | None:
    """The connector whose connections are the accounts of the registered channel ``channel``, or ``None``."""
    return getattr(resolve_channel(channel), "connector_id", None)


async def routed_identity(create: ChannelConversationRouteCreate, *, owner: str) -> str:
    """The ``our_identity`` the route of the body ``create``, owned by ``owner``, is stored with.

    Raises :class:`RouteWriteRefusedError` where the body names its account otherwise than its
    channel takes it, or names a connection ``owner`` may not route.
    """
    if create.our_identity is not None and channel_connector_id(_channel_of(create)) is not None:
        raise RouteWriteRefusedError(
            "our_identity is written from the connection: give connection_id", field="our_identity"
        )
    return await _account_identity(create, owner=owner)


def _channel_of(route: ChannelConversationRouteCreate) -> str:
    channel = door_channel(route.door)
    if channel is None:
        raise RuntimeError(f"channel route {route.route_name!r} has the door {route.door!r}, which names no channel")
    return channel


async def _account_identity(route: ChannelConversationRouteCreate, *, owner: str) -> str:
    """The identity of the account ``route`` answers for: its connection's, or the one it gives itself."""
    channel = _channel_of(route)
    connector_id = channel_connector_id(channel)
    if connector_id is None:
        if route.connection_id is not None:
            raise RouteWriteRefusedError(
                f"a {channel} route names no connection: {channel} has no connector", field="connection_id"
            )
        if route.our_identity is None:
            raise RouteWriteRefusedError(f"a {channel} route needs an identity: set our_identity", field="our_identity")
        return route.our_identity
    if route.connection_id is None:
        raise RouteWriteRefusedError(f"a {channel} route needs a connection: set connection_id", field="connection_id")
    return await _connection_identity(route.connection_id, channel=channel, connector_id=connector_id, owner=owner)


async def _connection_identity(connection_id: str, *, channel: str, connector_id: str, owner: str) -> str:
    """The account identity of ``connection_id``, a connection of ``connector_id`` that ``owner`` may use."""
    not_yours = f"connection {connection_id} is not yours"
    try:
        facts = (await load_connection(connection_id)).facts
    except ConnectionNotFoundError as exc:
        raise RouteWriteRefusedError(not_yours, field="connection_id") from exc
    if not facts.shared and facts.owner != owner:
        raise RouteWriteRefusedError(not_yours, field="connection_id")
    if facts.connector_id != connector_id:
        raise RouteWriteRefusedError(f"connection {connection_id} is not a {channel} connection", field="connection_id")
    if facts.account_identity is None:
        raise RouteWriteRefusedError(f"connection {connection_id} has no account identity", field="connection_id")
    return facts.account_identity


async def _unclaimed_channel_identity(
    manager: BaseConversationsManager, *, route_name: str, channel: str, our_identity: str, field: AccountField
) -> str:
    """The canonical ``our_identity`` a ``channel`` row is STORED under.

    Refused (:class:`RouteAccountTakenError`) when another route already claims that ``(channel, identity)``
    pair. Inbound routing
    matches the canonical form, so a second claimant would make every message to that identity
    unresolvable; it is refused here at the write instead. ``field`` is the one that gave the account.
    """
    try:
        identity = canonical_address(our_identity)
    except ValueError as exc:
        raise RouteWriteRefusedError(f"invalid our_identity: {exc}", field=field) from exc
    routes, _ = await manager.list_routes()
    for row in routes.values():
        if row.route_name != route_name and answers_for(row, channel, identity):
            raise RouteAccountTakenError(identity, row.route_name, field=field)
    return identity


def _assert_reply_texts_admitted(route: ConversationRoute) -> None:
    """Refuse a reply the route's door does not admit, and a text its reply could not be drawn with.

    The codes a channel declares are known only while it is registered, so a restored route of any
    other channel is written as it stands.
    """
    if route.reply_texts is None:
        return
    channel = door_channel(route.door)
    if channel is not None and channel not in tai42_app.channels.names():
        return
    admitted = admitted_reply_texts(channel)
    for code, by_locale in route.reply_texts.root.items():
        declaration = admitted.get(code)
        if declaration is None:
            raise RouteWriteRefusedError(f"reply_texts.{code}: {route.door} has no such reply")
        for locale, text in by_locale.root.items():
            try:
                declaration.check_text(text)
            except ValueError as exc:
                raise RouteWriteRefusedError(f"reply_texts.{code}.{locale}: {exc}") from exc


async def write_route(route: ConversationRoute, *, manager: BaseConversationsManager) -> RouteWriteResult:
    """Write ``route`` (an upsert) from the route door: each stored file it names is the writer's use of it.

    A channel route's ``our_identity`` is the one :func:`routed_identity` gave for its body. The door
    proves each stored id the writer may use and renders and compiles the expressions that name
    one, in the writer's reach; the rest is :func:`_write_route_checked`.
    """
    await _assert_bindable(route)
    await assert_templates_usable(route_template_refs(route), RouteWriteRefusedError)
    await _assert_stored_exprs_compile(route)
    return await _write_route_checked(route, manager=manager)


async def restore_route(route: ConversationRoute, *, manager: BaseConversationsManager) -> RouteWriteResult:
    """Write the restored ``route`` for its owner: each stored template id must be a stored file the records hold.

    A restore is no principal's use of those files and renders none of them: an expression that
    loads one, by id or by a literal or computed name, is rendered and compiled at each turn as
    the route's key, where a failure is the turn's. A channel route's ``our_identity`` is taken anew from
    the connection it names, for its owner; one whose channel is not registered is written as it stands.
    The rest is :func:`_write_route_checked`.
    """
    if isinstance(route, ChannelConversationRoute) and _channel_of(route) in tai42_app.channels.names():
        route = route.model_copy(update={"our_identity": await _account_identity(route, owner=route.owner)})
    await _assert_bindable(route)
    await assert_templates_recorded(route_template_refs(route), RouteWriteRefusedError)
    return await _write_route_checked(route, manager=manager)


async def _write_route_checked(route: ConversationRoute, *, manager: BaseConversationsManager) -> RouteWriteResult:
    """The route write once its bind and references are checked, minting its callback secret.

    In order: the reply texts, the form of the conversion lines, the inline expressions' compile, the canonical
    ``our_identity`` and its claim, then the store write.
    An ``api`` row that declares a ``callback_url`` gets a fresh ``callback_secret`` (returned
    once); every other row carries none. The store write refuses a door flip on a route that holds
    threads with :class:`DoorFlipRefusedError`, writing nothing.
    """
    _assert_reply_texts_admitted(route)
    try:
        check_lines(route.conversions)
    except ConversionLinesRefusedError as exc:
        raise RouteWriteRefusedError(str(exc)) from exc
    await _assert_inline_exprs_compile(route)
    update: dict[str, object] = {}
    # Only a ``channel`` row carries both; its identity is stored canonicalized.
    channel = door_channel(route.door)
    if channel is not None and route.our_identity is not None:
        update["our_identity"] = await _unclaimed_channel_identity(
            manager,
            route_name=route.route_name,
            channel=channel,
            our_identity=route.our_identity,
            field="our_identity" if route.connection_id is None else "connection_id",
        )
    # Signs the api-door callback; a ``channel`` row and a poll-only api row (no callback
    # declared) sign nothing and carry no secret.
    callback_secret = (
        secrets.token_urlsafe(32)
        if conversation_door_kind(route.door) == "api" and route.callback_url is not None
        else None
    )
    update["callback_secret"] = callback_secret
    stored = route.model_copy(update=update)
    created = await manager.put_route(stored)
    return RouteWriteResult(created=created, route=stored, callback_secret=callback_secret)


__all__ = [
    "RouteAccountTakenError",
    "RouteBindRefusedError",
    "RouteWriteRefusedError",
    "RouteWriteResult",
    "channel_connector_id",
    "restore_route",
    "routed_identity",
    "write_route",
]
