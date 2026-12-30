"""The one reply for an inbound message the channel recognises but cannot turn into a turn or an answer."""

from __future__ import annotations

import logging

from tai42_contract.app import tai42_app
from tai42_contract.conversations import InboundRejectionReason

logger = logging.getLogger(__name__)


async def notify_rejected(
    phone_number_id: str, wa_id: str, wamid: str, *, kind: str, reason: InboundRejectionReason
) -> None:
    """Send one reason-typed rejection notice and record the platform rejection event.

    A message that names no sender has no one to reply to: a WARNING names its ``wamid``. Sent
    under the message's ``wamid`` claim, so a Meta redelivery never sends a second reply.
    """
    if not wa_id:
        logger.warning("whatsapp inbound %s: cannot reply (no sender); %s %s not answered", wamid, reason.value, kind)
        return
    await tai42_app.conversations.notify_inbound_rejected(
        channel_id="whatsapp",
        recipient=wa_id,
        sender_identity=phone_number_id,
        kind=kind,
        reason=reason,
    )
