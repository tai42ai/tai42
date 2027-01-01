"""How an ask closed by its deadline is told from one somebody answered: by who is recorded as its answerer."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from tai42_contract.interactions import InteractionResponse, InteractionState

from tai42_skeleton.access_control.deployment import PLATFORM_PROVENANCE_PREFIX

if TYPE_CHECKING:
    from tai42_skeleton.interactions.store import AskHead

#: Recorded as the answerer of a park resolved by its expiry — in the platform's provenance
#: namespace, which no principal id lies in, so no answer's value can be taken for an expiry.
EXPIRY_ANSWERED_BY: Final[str] = f"{PLATFORM_PROVENANCE_PREFIX}expiry"


def is_expiry(response: InteractionResponse) -> bool:
    """Whether ``response`` is the platform's own, written as the ask's deadline passed."""
    return response.answered_by == EXPIRY_ANSWERED_BY


def expired_refusal(interaction_id: str, state: InteractionState | AskHead) -> str | None:
    """The refusal of an act on ``interaction_id`` where its ``state`` is expired; ``None`` where it is not."""
    if state.response is None or not is_expiry(state.response):
        return None
    return f"ask {interaction_id} expired"
