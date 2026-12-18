"""Who reads a conversation route's records, and how much of each.

A route's records are read by its readers through the one check and, on an api-door route, by
the principal a record's address names. The route's owner reads a record whole; every other
reader reads the caller projection.
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationRoute, conversation_door_kind
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.keys import _api_address_principal
from tai42_skeleton.conversations.turn.route_identity import ROUTE_FEATURE
from tai42_skeleton.ownership import acting_owns, check_act


async def assert_record_reader(route: ConversationRoute, address: str | None) -> None:
    """Assert the acting principal reads ``route``'s records addressed to ``address``.

    A reader of the route through the one check reads every record of it; on an api-door route
    the principal ``address`` names reads the records addressed to it. Anyone else meets the one
    check's refusal as it raised it. ``address`` ``None`` admits the route's readers alone.
    """
    try:
        await check_act(route, OwnershipAct.READ, name=route.route_name, feature=ROUTE_FEATURE)
    except (RecordOutOfReachError, RecordDisabledError):
        if address is None or not _address_names_the_acting_principal(route, address):
            raise


def _address_names_the_acting_principal(route: ConversationRoute, address: str) -> bool:
    """Whether ``route`` is an api-door route and ``address`` names the acting principal."""
    if conversation_door_kind(route.door) != "api":
        return False
    principal = acting_principal()
    return principal is not None and _api_address_principal(address) == principal


def record_view(record: ConversationRecord, route: ConversationRoute) -> dict[str, object]:
    """``record`` as the acting principal reads it, ``route`` its route.

    The whole record where the acting principal owns the route, whose key the turn ran as; the
    caller projection otherwise.
    """
    return record.view() if acting_owns(route) else record.caller_view()
