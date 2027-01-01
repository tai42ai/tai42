"""The redis-backend guard shared by every routing operation.

Also holds the read guards (route existence, a route's own record, uniform not-founds).
"""

from __future__ import annotations

import sys

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.operations import NotFoundError
from tai42_skeleton.operations.errors import NotSupportedError

# Surfaced before a create does any bind work it would then have to discard.
_NO_BACKEND = "conversation routes require the redis conversations backend"


# The ``operations.conversations`` package instance THIS submodule belongs to, captured from
# ``sys.modules`` at import. A registry reload pops and re-imports the whole package, so each
# generation's submodules bind to their OWN package object here — a stale-but-orphaned handler
# then still reads (and a test still patches) the same generation it was built with. This is the
# package-alias test-double seam for ``get_conversations_manager``/``resolve_caller``/
# ``assert_runs_as_bindable``.
_pkg = sys.modules["tai42_skeleton.operations.conversations"]


def _require_backend() -> BaseConversationsManager:
    """The durable conversations manager every routing operation and store read goes through."""
    manager = _pkg.get_conversations_manager()
    if not manager.durable:
        raise NotSupportedError(_NO_BACKEND)
    return manager


async def _require_route(manager: BaseConversationsManager, route_name: str) -> ConversationRoute:
    """The route a thread read is against.

    Refuses a read on a route that does not exist, so an unknown route is a loud 404 and not an
    empty listing. Called only once the reader is authorized: existence is a fact the answer
    discloses.
    """
    route = await manager.get_route(route_name)
    if route is None:
        raise NotFoundError(f"conversation route not found: {route_name!r}")
    return route


async def _route_record(
    manager: BaseConversationsManager, route_name: str, message_id: str
) -> ConversationRecord | None:
    """The record ``message_id`` where the route ``route_name`` holds it, ``None`` for a missing or another route's."""
    record = await manager.records.get_record(message_id)
    return record if record is not None and record.route_name == route_name else None


def _record_not_found(message_id: str) -> NotFoundError:
    """The uniform not-found for a record that is absent or on another route."""
    return NotFoundError(f"conversation record not found: {message_id!r}")


def _thread_not_found(thread_id: str) -> NotFoundError:
    """The uniform not-found the thread reads give for a thread that is absent, expired, or misrouted.

    Covers a thread that is absent, expired under the retention TTL, or keyed to another route.
    """
    return NotFoundError(f"conversation thread not found: {thread_id!r}")
