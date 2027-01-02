"""The binding step: a session's connect ask for a channel's account writes the route that answers it.

The step runs as the person the ask addresses, over the connection they made. The account's route is
created for the session, or their own is given the connection and the session as its target; moving one
from another target asks their word first.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectAsk, ConnectAskConfirm, ConnectionRecord
from tai42_contract.conversations import (
    ROUTE_KIND,
    ChannelConversationRoute,
    ChannelConversationRouteCreate,
    ConversationRoute,
    channel_door,
)
from tai42_contract.ownership import created_ownership
from tai42_contract.record_target import TOOL_TARGET_ONLY_PROGRAMS

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.authz.execution import runs_as_to_bind
from tai42_skeleton.conversations.address import answers_for, canonical_address
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.route_writes import (
    RouteAccountTakenError,
    RouteWriteRefusedError,
    channel_connector_id,
    routed_identity,
    write_route,
)
from tai42_skeleton.ownership.check import acting_owns
from tai42_skeleton.ownership.owner_write import owners_upsert

#: The programs written against a tool's arguments and result, which a session target cannot read.
_TOOL_PROGRAMS = ("start_expr", *TOOL_TARGET_ONLY_PROGRAMS, "reply_expr")


async def bind_connect_ask(record: ConnectionRecord, ask: ConnectAsk) -> None:
    """Make the account of ``record`` answer the session of ``ask``; nothing for a connector no channel names.

    Raises :class:`~tai42_contract.connectors.ConnectAskConfirm` where the person's own route of the
    account has another target and ``ask`` carries no confirm. A route of the account that is another
    person's, a route of another account under the name a create takes, and each refusal of the route
    write raise with no route written.
    """
    channel = _channel_of_connector(record.connector_id)
    if channel is None:
        return
    if record.account_identity is None:
        raise RouteWriteRefusedError(
            f"connection {record.connection_id} has no account identity", field="connection_id"
        )
    account = canonical_address(record.account_identity)
    manager = get_conversations_manager()
    standing = await _account_route(manager, channel, account)
    if standing is not None and not acting_owns(standing):
        raise RouteAccountTakenError(account, standing.route_name, field="connection_id")
    route_name = _minted_name(channel, account) if standing is None else standing.route_name
    async with owners_upsert(ROUTE_KIND, route_name, read=lambda: manager.get_route(route_name)) as decided:
        row = decided.record
        if row is not None:
            _assert_may_bind(row, channel, account, ask)
        body = ChannelConversationRouteCreate(
            route_name=route_name,
            door=channel_door(channel),
            target_kind="session",
            target_name=ask.session_id,
            connection_id=record.connection_id,
        )
        bound = {
            "target_kind": body.target_kind,
            "target_name": body.target_name,
            "connection_id": body.connection_id,
            "our_identity": await routed_identity(body, owner=decided.owner),
        }
        if row is None:
            fields = {**body.model_dump(), **created_ownership(decided.owner), **bound, **await _minted_key(route_name)}
        else:
            runs_as_to_bind(ROUTE_KIND.noun.one, row.runs_as)
            fields = {**_kept_fields(row), **bound}
        await write_route(ChannelConversationRoute.model_validate(fields), manager=manager)


def _channel_of_connector(connector_id: str) -> str | None:
    """The channel whose accounts are the connections of ``connector_id``, or ``None``."""
    return next((name for name in tai42_app.channels.names() if channel_connector_id(name) == connector_id), None)


async def _account_route(manager: BaseConversationsManager, channel: str, account: str) -> ConversationRoute | None:
    """The route of ``channel`` that answers for ``account``, whoever owns it; the write's claim keeps it the one."""
    routes, _ = await manager.list_routes()
    return next((route for route in routes.values() if answers_for(route, channel, account)), None)


def _minted_name(channel: str, account: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", f"{channel}-{account}".lower())


def _assert_may_bind(row: ConversationRoute, channel: str, account: str, ask: ConnectAsk) -> None:
    """Refuse ``row``, the route standing under the name, where it is not ``account``'s or its move is not confirmed."""
    if not answers_for(row, channel, account):
        raise RouteWriteRefusedError(f"route {row.route_name} stands and does not answer for {account}")
    if (row.target_kind, row.target_name) != ("session", ask.session_id) and not ask.confirm:
        raise ConnectAskConfirm(f"{account} is routed to {row.target_kind} {row.target_name}. Move it to this session?")


def _kept_fields(row: ConversationRoute) -> dict[str, Any]:
    """The fields of ``row`` a session target takes: all of them, less the programs of a tool target."""
    return row.model_dump(exclude=set(_TOOL_PROGRAMS) if row.target_kind == "tool" else None)


async def _minted_key(route_name: str) -> dict[str, str]:
    """The key the created route runs as: the acting person's, with their grants; none with access control off.

    Its id is new at each mint: the key outlives its route, and an id in use is refused.
    """
    if not access_control_settings().enable:
        return {}
    # A reload imports the operations anew, so the serving ones are read at the call.
    from tai42_skeleton.operations._authority import resolve_caller
    from tai42_skeleton.operations.api_keys.keys import create_api_key

    description = f"route {route_name}"
    key_id = f"{description} {secrets.token_hex(4)}"
    caller = await resolve_caller()
    minted = await create_api_key(
        user_id=key_id,
        description=description,
        scopes=caller.policy.scopes,
        policy_data=None,
        condition=None,
        owner_user_id=None,
    )
    return {"runs_as": key_id, "runs_as_fingerprint": minted["key_fingerprint"]}


def register_connect_ask_binding() -> None:
    """Register the step on the live app's connect-ask seam; the steps are reset at each start."""
    tai42_app.connectors.register_connect_ask_step(bind_connect_ask)


__all__ = ["bind_connect_ask", "register_connect_ask_binding"]
