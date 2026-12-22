"""The identity a conversation route's turn runs as, the turn's use of the route, and a refused bind's failed turn."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from tai42_contract.conversations import ConversationRoute
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _tool_error, _ToolOutcome
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.ownership import check_act
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger("tai42_skeleton.conversations.turn")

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


def route_turn_principal(route: ConversationRoute) -> str:
    """The principal a turn of ``route`` acts as: the route's owner, who holds its key, or the deployment's own."""
    return route.owner if access_control_settings().enable else DEPLOYMENT_PRINCIPAL


async def bind_route_turn(stack: AsyncExitStack, route: ConversationRoute) -> CallerIdentity | _ToolOutcome:
    """Enter the route's turn identity on ``stack`` and answer it.

    A refused bind or use — a key that cannot be bound or is not the owner's, a disabled route — is the turn's failure
    owed the ``unavailable`` line; any other failure of the bind is its ``error`` outcome.
    """
    try:
        return await stack.enter_async_context(route_turn_identity(route))
    except (PermissionDeniedError, RecordDisabledError, RecordOutOfReachError) as exc:
        return _FailedOutcome(error=f"turn denied: {error_text(exc)}", reply=None, owed="unavailable")
    except Exception as exc:
        logger.exception("conversations: binding the turn of route %r failed", route.route_name, exc_info=exc)
        return _tool_error(f"turn error: {error_text(exc)}")
