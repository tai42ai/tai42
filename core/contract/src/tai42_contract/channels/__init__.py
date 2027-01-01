"""Channel delivery contracts.

A :class:`Channel` pushes an ``ask`` question to a human on a specific
medium (Telegram, Slack, SMS, ...) and bridges the human's reply back into the
interactions store by claiming it, in-process, for the question the delivery's
``callback_url`` names.
Channels are registered on the app handle (``tai42_app.channels``) by channel
plugins and looked up by name when ``ask`` is called with ``channel=...``.
Delivery either returns a :class:`SendOutcome` (success) or raises
:class:`ChannelDeliveryError` (any failure) — never a bool.

A channel also sends fire-and-forget notifications: ``notify`` pushes one
:class:`ChannelNotification` to a human with no interaction, no ticket, and no
reply path, under the same loud-failure rule; it returns a :class:`SendOutcome`
naming the identity and address it sent from and to and the per-message ids the
medium assigned the send (empty when the medium exposes none), never a bool.
Before either send, ``resolve_address`` gives the :class:`ChannelAddress` the
channel would send to, or raises :class:`ChannelAddressError`.

When a delivered question ends before its deadline, the channel's own claimed reply included, the
platform hands the channel a :class:`ChannelSettlement` through the channel's optional
``settle`` member, so the channel releases what it kept for that question and settles what its
medium shows of it.

A channel whose medium has emoji reactions hands a participant's one over as a
:class:`MessageReactionIn`, and puts a :class:`MessageReaction` on a participant's message through
its optional ``react_to_message`` member.

A channel whose medium limits free-form replies to a window after the client's last message
reports that window as a :class:`ReplyWindow` through its optional ``reply_window`` member.
"""

from __future__ import annotations

# The caps imported ``as`` their own names, here and below, are part of the channels attribute surface
# (read by the conversations part shapes and by the ask/notify helpers) though not in the
# ``*`` export; the explicit-alias re-export keeps them importable from this package.
from tai42_contract.channels.addresses import NOTIFICATION_ADDRESS_MAX_CHARS as NOTIFICATION_ADDRESS_MAX_CHARS
from tai42_contract.channels.composition import check_interactive_composition
from tai42_contract.channels.correlation import Correlation, CorrelationStore
from tai42_contract.channels.delivery import ChannelAddress, ChannelDelivery, MessageReaction, SendOutcome
from tai42_contract.channels.errors import (
    AnswerForwardError,
    ChannelAddressError,
    ChannelDeliveryError,
    ChannelInputError,
)
from tai42_contract.channels.inbound import (
    AnswerClaim,
    AnswerClaimOutcome,
    InboundAnswerOutcome,
    InboundAnswerResult,
    InboundBridge,
    MessageReactionIn,
    ReactionClaim,
)
from tai42_contract.channels.notification import NOTIFICATION_MESSAGE_MAX_CHARS as NOTIFICATION_MESSAGE_MAX_CHARS
from tai42_contract.channels.notification import ChannelNotification, MessageContent
from tai42_contract.channels.options import (
    NOTIFICATION_FOOTER_MAX_CHARS,
    NOTIFICATION_SECTIONS_MAX,
    OPTION_ID_MAX_CHARS,
    LinkOption,
    Option,
    OptionSection,
    ReplyOption,
    check_footer,
    check_header,
    check_options,
    check_sections,
)
from tai42_contract.channels.options import NOTIFICATION_OPTION_MAX_CHARS as NOTIFICATION_OPTION_MAX_CHARS
from tai42_contract.channels.options import NOTIFICATION_OPTIONS_MAX as NOTIFICATION_OPTIONS_MAX
from tai42_contract.channels.protocol import Channel
from tai42_contract.channels.reply_window import ReplyWindow
from tai42_contract.channels.settlement import ChannelSettlement, SettlementEnd, is_settlement_end
from tai42_contract.channels.templates import ChannelTemplate

__all__ = [
    "NOTIFICATION_FOOTER_MAX_CHARS",
    "NOTIFICATION_SECTIONS_MAX",
    "OPTION_ID_MAX_CHARS",
    "AnswerClaim",
    "AnswerClaimOutcome",
    "AnswerForwardError",
    "Channel",
    "ChannelAddress",
    "ChannelAddressError",
    "ChannelDelivery",
    "ChannelDeliveryError",
    "ChannelInputError",
    "ChannelNotification",
    "ChannelSettlement",
    "ChannelTemplate",
    "Correlation",
    "CorrelationStore",
    "InboundAnswerOutcome",
    "InboundAnswerResult",
    "InboundBridge",
    "LinkOption",
    "MessageContent",
    "MessageReaction",
    "MessageReactionIn",
    "Option",
    "OptionSection",
    "ReactionClaim",
    "ReplyOption",
    "ReplyWindow",
    "SendOutcome",
    "SettlementEnd",
    "check_footer",
    "check_header",
    "check_interactive_composition",
    "check_options",
    "check_sections",
    "is_settlement_end",
]
