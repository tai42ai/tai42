"""The admissions a turn entry point runs before any write.

The reload gate is every door's; the hourly cap here is the api and the event door's.
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationRoute
from tai42_contract.errors import ServerReloadingError

from tai42_skeleton.app.reload_gate import REJECT_MESSAGE, reload_gate
from tai42_skeleton.conversations.caps import AddressAdmission, AddressRateLimitedError, TurnCaps
from tai42_skeleton.conversations.turn.keys import _api_bucket_key, _deferred_bucket_key
from tai42_skeleton.states.outbox.drain import current_applying_save


def refuse_turn_while_reloading() -> None:
    """Refuse a new turn while a config reload holds the reload gate.

    Called before any record, claim or caps slot is written, so a refused turn leaves nothing
    behind and a redelivery is processed in full. :class:`ServerReloadingError` is retriable and
    is neither a ``ValueError`` nor a ``LookupError``, so no channel door acknowledges and drops it.
    """
    if reload_gate.reloading:
        raise ServerReloadingError(REJECT_MESSAGE)


def admit_caller(caps: TurnCaps, route: ConversationRoute, caller_principal: str, thread_id: str) -> None:
    """Take one turn of the hourly cap for a submission into ``thread_id``, or raise :class:`AddressRateLimitedError`.

    A submission is counted on its ``caller_principal`` on ``route``. A deferred call of a pending save has no
    caller to take a refusal, so it is counted on the conversation it enters, apart from that conversation's
    participants and callers, and never at a rate below the route's own.
    """
    rate = caps.effective_rate(route.turns_per_hour_override)
    if current_applying_save() is None:
        bucket_key = _api_bucket_key(route.route_name, caller_principal)
        over = f"caller {caller_principal!r} is over its rate cap of {rate}/hour on route {route.route_name!r}"
    else:
        rate = max(caps.settings.deferred_turns_per_hour, rate)
        bucket_key = _deferred_bucket_key(thread_id)
        over = f"deferred calls into conversation {thread_id!r} are over their rate cap of {rate}/hour"
    if caps.admit_address(bucket_key, rate) is not AddressAdmission.ADMIT:
        raise AddressRateLimitedError(f"{over}; retry after a short wait")
