"""The withdrawal of a session's ask: closed unanswered, so it leaves every inbox and a later answer is refused.

A session's ask ends with what it waits on. The platform's withdrawal closes it and fires nothing: the
session already wrote the ask's end. A person's cancel closes it and fires its continuation with the
cancel provenance, so the session reads the withdrawal on the path an answer takes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.interactions import InteractionResponse, InteractionState
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.user import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.channels.settle import settle_channel_delivery
from tai42_skeleton.interactions.continuation_dispatch import (
    CANCEL_ANSWERED_BY,
    continuation_due_timing,
    fire_continuation_after_claim,
)
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

#: The provenance a session records on the ask it withdraws itself: what the ask waited on ended.
SESSION_WITHDRAWN_BY = f"{PLATFORM_PROVENANCE_PREFIX}session"

#: Why a person's cancel withdrew an ask.
CANCELLED_CAUSE = "cancelled"


def ask_withdrawn_text(interaction_id: str, cause: str) -> str:
    """The refusal of an act on a withdrawn ask."""
    return f"ask {interaction_id} was withdrawn ({cause})"


def withdrawn_refusal(state: InteractionState) -> str | None:
    """The refusal of an act on ``state``'s ask where it was withdrawn; ``None`` where it was not."""
    if state.status != "withdrawn":
        return None
    if state.withdrawn_cause is None:
        raise AssertionError("a withdrawn state names its cause")
    return ask_withdrawn_text(state.request.interaction_id, state.withdrawn_cause)


async def lost_claim_refusal(r: Any, store: InteractionStore, interaction_id: str) -> str | None:
    """Read ``interaction_id`` again after an act lost its claim on it: why the act is refused.

    The withdrawn refusal where a withdrawal won the claim, ``None`` where an answer won it; a state gone since the
    claim raises ``LookupError``.
    """
    state = await store.get_state(r, interaction_id)
    if state is None:
        raise LookupError(f"interaction {interaction_id} is gone")
    return withdrawn_refusal(state)


def _withdrawal(interaction_id: str, withdrawn_by: str) -> InteractionResponse:
    return InteractionResponse(
        interaction_id=interaction_id, answer=None, answered_by=withdrawn_by, answered_at=datetime.now(UTC)
    )


async def withdraw_session_ask(interaction_id: str, cause: str) -> bool:
    """Close the session's pending ask ``interaction_id`` as withdrawn for ``cause``, firing nothing.

    ``False`` where it was resolved already or is gone: nothing is written or settled then.
    """
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, interaction_id)
        if state is None:
            return False
        withdrawn = await store.record_withdrawal(
            r, _withdrawal(interaction_id, SESSION_WITHDRAWN_BY), state.group_id, cause=cause
        )
    if withdrawn:
        await _settle_withdrawn(state)
    return withdrawn


async def cancel_session_ask(r: Any, store: InteractionStore, state: InteractionState) -> bool:
    """Withdraw a session's pending ask for a person's cancel and fire its continuation with the cancel provenance.

    ``False`` where it was resolved between the read and the claim: nothing is written, fired or settled then.
    """
    interaction_id = state.request.interaction_id
    response = _withdrawal(interaction_id, CANCEL_ANSWERED_BY)
    due_ttl, due_first_attempt_at_ms = continuation_due_timing(interactions_settings())
    withdrawn = await store.record_withdrawal(
        r,
        response,
        state.group_id,
        cause=CANCELLED_CAUSE,
        continuation_due_ttl=due_ttl,
        continuation_first_attempt_at_ms=due_first_attempt_at_ms,
    )
    if withdrawn:
        await fire_continuation_after_claim(r, store, state.request, response)
        await _settle_withdrawn(state)
    return withdrawn


async def _settle_withdrawn(state: InteractionState) -> None:
    """Settle the channel delivery of ``state``'s ask, withdrawn."""
    request = state.request
    await settle_channel_delivery(
        channel=request.channel, recipient=request.recipient, interaction_id=request.interaction_id, end="withdrawn"
    )


__all__ = [
    "CANCELLED_CAUSE",
    "SESSION_WITHDRAWN_BY",
    "ask_withdrawn_text",
    "cancel_session_ask",
    "lost_claim_refusal",
    "withdraw_session_ask",
    "withdrawn_refusal",
]
