"""An ask's delivery as a test drives it: its time window and its question's delivery frame."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from tai42_contract.channels import ChannelDelivery

from tai42_skeleton.interactions.ask.timing import DeadlineWindow


def delivery_window(seconds: float) -> DeadlineWindow:
    """An ask's time window of ``seconds`` from now, on the running loop's clock."""
    now = datetime.now(UTC)
    return DeadlineWindow(
        budget=seconds,
        created_at=now,
        timeout_at=now + timedelta(seconds=seconds),
        deadline=asyncio.get_running_loop().time() + seconds,
    )


def delivery_frame(
    window: DeadlineWindow, *, interaction_id: str = "i-1", recipient: str | None = None, question: str = "?"
) -> ChannelDelivery:
    """A text question's delivery frame due at ``window``'s deadline."""
    return ChannelDelivery(
        interaction_id=interaction_id,
        recipient=recipient,
        question=question,
        answer_format="text",
        sensitive=False,
        callback_url="https://h.example/api/interactions/callback/tk",
        timeout_at=window.timeout_at,
    )
