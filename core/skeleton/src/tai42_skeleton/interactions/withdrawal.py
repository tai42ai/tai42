"""The withdrawal of a session's ask: pruned unanswered, so no copy of it stays and a later answer is refused.

A session's ask ends with what it waits on. The platform's withdrawal closes it and fires nothing: the
session already wrote the ask's end; an ask not persisted yet is marked withdrawn in advance, so its persist is
refused. A person's cancel closes it and fires its continuation with the
cancel provenance, so the session reads the withdrawal on the path an answer takes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from tai42_contract.interactions import InteractionResponse
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.user import PLATFORM_PROVENANCE_PREFIX
from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.interactions.continuation_dispatch import (
    CANCEL_ANSWERED_BY,
    continuation_due_timing,
    dispatch_continuation,
)
from tai42_skeleton.interactions.expiry import expired_refusal
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore, ttl

logger = logging.getLogger(__name__)

#: The provenance a session records on the ask it withdraws itself: what the ask waited on ended.
SESSION_WITHDRAWN_BY = f"{PLATFORM_PROVENANCE_PREFIX}session"

#: Why a person's cancel withdrew an ask.
CANCELLED_CAUSE = "cancelled"


def ask_withdrawn_text(interaction_id: str, cause: str) -> str:
    """The refusal of an act on a withdrawn ask."""
    return f"ask {interaction_id} was withdrawn ({cause})"


async def withdrawn_mark_refusal(r: Any, store: InteractionStore, interaction_id: str) -> str | None:
    """The refusal of an act on an ask no state is held of while its withdrawn mark stands; ``None`` without one."""
    cause = await store.withdrawn_mark(r, interaction_id)
    return ask_withdrawn_text(interaction_id, cause) if cause is not None else None


async def lost_claim_refusal(r: Any, store: InteractionStore, interaction_id: str) -> str | None:
    """Read ``interaction_id`` again after an act lost its claim on it: why the act is refused.

    The expired refusal where the ask's expiry won it, ``None`` where an answer won it; a state gone since the
    claim, a withdrawn ask's among them, raises ``LookupError``.
    """
    state = await store.ask_head(r, interaction_id)
    if state is None:
        raise LookupError(f"interaction {interaction_id} is gone")
    return expired_refusal(interaction_id, state)


def _withdrawal(interaction_id: str, withdrawn_by: str) -> InteractionResponse:
    return InteractionResponse(
        interaction_id=interaction_id, answer=None, answered_by=withdrawn_by, answered_at=datetime.now(UTC)
    )


def cancel_response(interaction_id: str) -> InteractionResponse:
    """The reply that tells an ask's asker a person's cancel withdrew it."""
    return _withdrawal(interaction_id, CANCEL_ANSWERED_BY)


def is_cancel(response: InteractionResponse) -> bool:
    """Whether ``response`` is the platform's own, written as a cancel withdrew the ask."""
    return response.answered_by == CANCEL_ANSWERED_BY


async def withdraw_session_ask(interaction_id: str, cause: str, *, expiry_at: datetime) -> bool:
    """Close the session's pending ask ``interaction_id`` as withdrawn for ``cause``, firing nothing.

    ``True`` where this call closed the ask, or where no state of it is held and its withdrawn mark stands until
    ``expiry_at``, written now or by an earlier close. ``False`` where it was answered already, or is gone past its
    expiry: nothing is written then. A settle another end owes is left to its own completion.
    """
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, interaction_id)
        if state is None:
            until_ms = ttl.instant_ms(expiry_at)
            if await store.mark_withdrawn_before_persist(r, interaction_id, cause, until_ms=until_ms):
                return True
            # Not marked: persisted since the read, or past its expiry.
            state = await store.get_state(r, interaction_id)
            if state is None:
                return False
        withdrawn = await store.record_withdrawal(
            r, _withdrawal(interaction_id, SESSION_WITHDRAWN_BY), state.group_id, cause=cause
        )
        if withdrawn:
            await complete_owed_settle(r, store, interaction_id)
    return withdrawn


async def cancel_session_ask(r: Any, store: InteractionStore, interaction_id: str, group_id: str) -> bool:
    """Withdraw a session's pending ask for a person's cancel and fire its continuation with the cancel provenance.

    What the continuation fires with is read before the claim, which prunes the ask. ``False`` where the ask was
    resolved before the claim: nothing is written, fired or settled then. An ask whose question cannot be read is
    withdrawn too; its continuation is left to the withdrawal's due record.
    """
    try:
        state = await store.get_state(r, interaction_id)
    except (KeyError, ValueError):
        logger.exception(
            "the question of ask %s cannot be read, so its cancel does not tell its session at once; the "
            "continuation-due record the cancel leaves does",
            interaction_id,
        )
        state = None
    fingerprint = await store.continuation_fingerprint(r, interaction_id)
    response = cancel_response(interaction_id)
    due_horizon, due_first_attempt_at_ms = continuation_due_timing(interactions_settings())
    withdrawn = await store.record_withdrawal(
        r,
        response,
        group_id,
        cause=CANCELLED_CAUSE,
        continuation_horizon=due_horizon,
        continuation_first_attempt_at_ms=due_first_attempt_at_ms,
    )
    if withdrawn:
        # The channel's hold ends before the run goes on, so its next question finds the conversation free.
        await complete_owed_settle(r, store, interaction_id)
        if state is not None:
            dispatch_continuation(store, state.request, fingerprint, response)
    return withdrawn


__all__ = [
    "CANCELLED_CAUSE",
    "SESSION_WITHDRAWN_BY",
    "ask_withdrawn_text",
    "cancel_response",
    "cancel_session_ask",
    "is_cancel",
    "lost_claim_refusal",
    "withdraw_session_ask",
    "withdrawn_mark_refusal",
]
