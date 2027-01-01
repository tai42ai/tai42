"""The names the recording channels answer under, importable without registering them."""

from __future__ import annotations

from typing import Final

#: The recording channel that delivers forms, and the one that delivers none.
RECORDING_CHANNEL: Final = "recording"
RECORDING_PLAIN_CHANNEL: Final = "recording_plain"

#: The inbound path of a recording channel; ``{channel}`` its name.
RECORDING_INBOUND_PATH: Final = "/api/e2e/channels/{channel}/inbound"

#: A recipient address holding this mark has its form deliveries refused with a ``ChannelInputError``.
REFUSES_FORMS_MARK: Final = "refuses-forms"

#: A recipient address holding this mark has every delivery refused with a ``ChannelInputError``.
REFUSES_DELIVERIES_MARK: Final = "refuses-deliveries"

#: A recipient address holding this mark has every notice refused with a ``ChannelDeliveryError``.
REFUSES_NOTICES_MARK: Final = "refuses-notices"

#: A recipient address holding this mark has its first notice never answered, ended by the platform's send bound;
#: every later notice to it answers at once.
OUTWAITS_FIRST_NOTICE_MARK: Final = "outwaits-first-notice"

#: The emoji the recording channels refuse with a ``ChannelInputError``; every other one is taken.
REFUSED_EMOJI: Final = "refused-emoji"


def recording_key(recipient: str) -> str:
    """The probe key a recording channel records its acts for ``recipient`` under."""
    return f"recording_channel:{recipient}"


__all__ = [
    "OUTWAITS_FIRST_NOTICE_MARK",
    "RECORDING_CHANNEL",
    "RECORDING_INBOUND_PATH",
    "RECORDING_PLAIN_CHANNEL",
    "REFUSED_EMOJI",
    "REFUSES_DELIVERIES_MARK",
    "REFUSES_FORMS_MARK",
    "REFUSES_NOTICES_MARK",
    "recording_key",
]
