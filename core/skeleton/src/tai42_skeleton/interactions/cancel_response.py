"""What the asker of a withdrawn ask is told: the reply that carries a cancel, and the words of the refusal."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from tai42_contract.interactions import InteractionResponse

from tai42_skeleton.access_control.deployment import PLATFORM_PROVENANCE_PREFIX

# The answerer a person's cancel records: in the platform's provenance namespace, so no principal id can equal it.
CANCEL_ANSWERED_BY: Final[str] = f"{PLATFORM_PROVENANCE_PREFIX}cancel"

#: Why a person's cancel withdrew an ask.
CANCELLED_CAUSE = "cancelled"


def ask_withdrawn_text(interaction_id: str, cause: str) -> str:
    """The refusal of an act on a withdrawn ask."""
    return f"ask {interaction_id} was withdrawn ({cause})"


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


__all__ = ["CANCELLED_CAUSE", "CANCEL_ANSWERED_BY", "ask_withdrawn_text", "cancel_response", "is_cancel"]
