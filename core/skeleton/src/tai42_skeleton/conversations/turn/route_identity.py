"""The identity a conversation route's turn runs as, and the turn's use of the route."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_contract.conversations import ConversationRoute
from tai42_contract.ownership import OwnershipAct

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.ownership import check_act

#: The role-gated feature the conversation routes' doors sit under.
ROUTE_FEATURE = "conversations"


@asynccontextmanager
async def route_turn_identity(route: ConversationRoute) -> AsyncIterator[CallerIdentity]:
    """Run the ``async with`` body — one turn of ``route`` — as the route's ``runs_as`` key, and yield the identity.

    The key must be one of the route's owner's, and the turn is a use of the route: a disabled
    route is refused ``route <name> is disabled`` before the body.
    """
    async with bind_execution_identity(
        route.runs_as, bound_fingerprint=route.runs_as_fingerprint, door=route.door, owner=route.owner
    ) as identity:
        await check_act(route, OwnershipAct.USE, name=route.route_name, feature=ROUTE_FEATURE)
        yield identity
