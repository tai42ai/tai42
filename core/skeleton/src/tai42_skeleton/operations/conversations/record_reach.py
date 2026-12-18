"""Who reads a conversation route's records, and how much of each.

A route's records are read by its readers through the one check and, on an api-door route, by
the principal a thread's name holds. The route's owner reads a record whole; every other reader
reads the caller projection.
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationRoute, conversation_door_kind
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.thread_ids import RouteThreadId, ThreadIdError, parse_thread_id
from tai42_skeleton.conversations.turn.keys import _api_address_principal
from tai42_skeleton.conversations.turn.route_identity import ROUTE_FEATURE
from tai42_skeleton.ownership import acting_owns, check_act


async def assert_thread_reader(route: ConversationRoute, thread_id: str | None) -> None:
    """Assert the acting principal reads the records of ``route``'s thread ``thread_id``.

    A reader of the route through the one check reads every thread of it; the principal an
    api-door thread's name holds reads that thread. Anyone else meets the one check's refusal as
    it raised it. ``thread_id`` ``None`` admits the route's readers alone.
    """
    try:
        await check_act(route, OwnershipAct.READ, name=route.route_name, feature=ROUTE_FEATURE)
    except (RecordOutOfReachError, RecordDisabledError):
        if thread_id is None or not _thread_names_the_acting_principal(route, thread_id):
            raise


def _thread_names_the_acting_principal(route: ConversationRoute, thread_id: str) -> bool:
    """Whether ``thread_id`` is an api-door thread of ``route`` whose name holds the acting principal."""
    if conversation_door_kind(route.door) != "api":
        return False
    try:
        parsed = parse_thread_id(thread_id)
    except ThreadIdError:
        # An id outside the thread grammar names no principal.
        return False
    principal = acting_principal()
    return (
        principal is not None
        and isinstance(parsed, RouteThreadId)
        and parsed.route_name == route.route_name
        and _api_address_principal(parsed.client_address) == principal
    )


def record_view(record: ConversationRecord, route: ConversationRoute) -> dict[str, object]:
    """``record`` as the acting principal reads it, ``route`` its route.

    The whole record where the acting principal owns the route, whose key the turn ran as; the
    caller projection otherwise.
    """
    return record.view() if acting_owns(route) else record.caller_view()
