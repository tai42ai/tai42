"""The recipient of a send, the one address they are kept under, and the template allowlist fence.

Freeform sends go to any caller-supplied recipient (Meta's 24-hour window is the
fence); a TEMPLATE send is the one Meta delivers cold, so it keeps an operator
fence — the recipient must be allowlisted or a known contact.
"""

from __future__ import annotations

from tai42_contract.channels import ChannelAddressError, ChannelDeliveryError, ChannelTemplate

from tai42_channel_whatsapp.client import SentMessage, is_vendor_id, send_template
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.correlation import is_known_contact
from tai42_channel_whatsapp.settings import WhatsAppSettings

# What a caller may write a number with, beside its digits.
_TYPED_MARKS = str.maketrans("", "", "+ -.()")


def require_recipient(requested: str | None) -> str:
    """The caller-supplied recipient, or raise :class:`ChannelAddressError`.

    This channel has no operator default recipient.
    """
    if requested is None:
        raise ChannelAddressError("no recipient requested and this channel has no default recipient; request a wa_id")
    return requested


def canonical_wa_id(recipient: str) -> str:
    """The one address of ``recipient`` on this channel: the spelling Meta names an inbound sender by.

    A number is its digits, whatever ``+``, spaces, hyphens, dots and parentheses it was typed with;
    Meta's own id of a person is kept as given.
    """
    if is_vendor_id(recipient):
        return recipient
    return recipient.translate(_TYPED_MARKS)


async def _admit_template_recipient(settings: WhatsAppSettings, number: SendingNumber, address: str) -> None:
    """Refuse a TEMPLATE send to ``address`` unless it passes the fence.

    It must be on the allowlist, compared as :func:`canonical_wa_id` spells an entry, OR a known
    contact of ``number``: a participant is "known" to the number they actually messaged.
    """
    if address in {canonical_wa_id(entry) for entry in settings.allowed_recipients}:
        return
    if await is_known_contact(number.phone_number_id, address):
        return
    raise ChannelDeliveryError(
        f"template send to {address!r} refused: not on CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS and not a known "
        f"contact of {number.phone_number_id} within the configured window"
    )


async def send_fenced_template(
    settings: WhatsAppSettings, number: SendingNumber, address: str, to: str, template: ChannelTemplate
) -> list[SentMessage]:
    """Enforce the template recipient policy on ``address``, then send the template to ``to``."""
    await _admit_template_recipient(settings, number, address)
    return [await send_template(number, to, template)]
