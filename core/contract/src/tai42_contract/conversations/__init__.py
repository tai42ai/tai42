"""Conversation bridge contract types.

The messaging bridge turns an inbound message — from an authed API caller or a
registered channel adapter — into an agent turn whose answer is durably stored and
delivered back. This package holds only the wire/record shapes that surface crosses;
the routing-row manager, turn engine, answer store and delivery executor are the
skeleton's, reached through its ``AppConversations`` facet.
"""

from __future__ import annotations

from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.conversations.answers import (
    AnswerPart,
    AnswerStatus,
    ConversationAnswer,
    joined_answer_text,
)
from tai42_contract.conversations.errors import ThreadQueueOverflowError
from tai42_contract.conversations.inbound import (
    EVENT_ID_MAX_CHARS,
    EVENT_KIND_RE,
    BlankInboundTextError,
    ConversationEvent,
    ConversationEventSubmission,
    ConversationMessage,
)
from tai42_contract.conversations.inbound_form import (
    INBOUND_FORM_MAX_BYTES,
    INBOUND_FORM_MAX_DEPTH,
    validate_bounded_object,
    validate_inbound_form,
)
from tai42_contract.conversations.inbound_media import (
    MEDIA_FILENAME_PARAM,
    MEDIA_ID_PARAM,
    MEDIA_KIND_PARAM,
    MEDIA_MIME_TYPE_PARAM,
    MEDIA_SHA256_PARAM,
    MEDIA_SIZE_PARAM,
    MEDIA_VOICE_PARAM,
    STICKER_ANIMATED_PARAM,
    InboundMediaKind,
    InboundRejectionReason,
)
from tai42_contract.conversations.overlap import OverlapPolicy, TurnSupersededError
from tai42_contract.conversations.persons import Person, PersonAddress
from tai42_contract.conversations.receipts import DeliveryReceipt
from tai42_contract.conversations.routes import (
    API_CONVERSATIONS_MESSAGES_DOOR_NAME,
    CHANNEL_DOOR_PATTERN,
    CHANNEL_DOOR_PREFIX,
    CHANNEL_NAME_PATTERN,
    CONVERSATION_DOOR_RULE,
    CONVERSATION_MODES,
    HTTPS_CALLBACK_PATTERN,
    ROUTE_KIND,
    ROUTE_NAME_RE,
    ApiConversationRoute,
    ApiConversationRouteCreate,
    ChannelConversationRoute,
    ChannelConversationRouteCreate,
    ConversationDoor,
    ConversationDoorKind,
    ConversationMode,
    ConversationRoute,
    ConversationRouteBody,
    ConversationRouteCreate,
    ConversationRouteCreateBody,
    ReplyTexts,
    RouteReplyExpr,
    RouteStartExpr,
    TargetBindValidator,
    channel_door,
    conversation_door_kind,
    door_channel,
    route_door_tag,
)
from tai42_contract.conversations.targets import (
    GREETING_PLACEHOLDER,
    PAIR_CODE_ALPHABET,
    PAIR_CODE_BODY_LENGTH,
    PAIR_CODE_PATTERN,
    PAIR_CODE_PREFIX,
    CrossTargetMergeError,
    MultichannelDisabledError,
    NotLinkedError,
    PairCodeInvalidError,
    TargetConversationConfig,
)
from tai42_contract.conversations.turn_ref import (
    ConversationTurnRef,
    current_conversation_turn,
    reset_conversation_turn,
    set_conversation_turn,
)
from tai42_contract.entry_params import (
    ENTRY_PARAM_KEY_RE,
    ENTRY_PARAM_VALUE_MAX_CHARS,
    ENTRY_PARAMS_MAX_COUNT,
    ENTRY_PARAMS_MAX_TOTAL_BYTES,
    validate_entry_params,
)
from tai42_contract.interactions.reply_text import NON_BLANK_PATTERN
from tai42_contract.reply_to import ReplyTo, ReplyToStatus

__all__ = [
    "API_CONVERSATIONS_MESSAGES_DOOR_NAME",
    "CHANNEL_DOOR_PATTERN",
    "CHANNEL_DOOR_PREFIX",
    "CHANNEL_NAME_PATTERN",
    "CONVERSATION_DOOR_RULE",
    "CONVERSATION_MODES",
    "ENTRY_PARAMS_MAX_COUNT",
    "ENTRY_PARAMS_MAX_TOTAL_BYTES",
    "ENTRY_PARAM_KEY_RE",
    "ENTRY_PARAM_VALUE_MAX_CHARS",
    "EVENT_ID_MAX_CHARS",
    "EVENT_KIND_RE",
    "GREETING_PLACEHOLDER",
    "HTTPS_CALLBACK_PATTERN",
    "INBOUND_FORM_MAX_BYTES",
    "INBOUND_FORM_MAX_DEPTH",
    "MEDIA_FILENAME_PARAM",
    "MEDIA_ID_PARAM",
    "MEDIA_KIND_PARAM",
    "MEDIA_MIME_TYPE_PARAM",
    "MEDIA_SHA256_PARAM",
    "MEDIA_SIZE_PARAM",
    "MEDIA_VOICE_PARAM",
    "NON_BLANK_PATTERN",
    "PAIR_CODE_ALPHABET",
    "PAIR_CODE_BODY_LENGTH",
    "PAIR_CODE_PATTERN",
    "PAIR_CODE_PREFIX",
    "ROUTE_KIND",
    "ROUTE_NAME_RE",
    "STICKER_ANIMATED_PARAM",
    "AnswerPart",
    "AnswerStatus",
    "ApiConversationRoute",
    "ApiConversationRouteCreate",
    "BlankInboundTextError",
    "ChannelConversationRoute",
    "ChannelConversationRouteCreate",
    "ConversationAnswer",
    "ConversationDoor",
    "ConversationDoorKind",
    "ConversationEvent",
    "ConversationEventSubmission",
    "ConversationMessage",
    "ConversationMode",
    "ConversationRoute",
    "ConversationRouteBody",
    "ConversationRouteCreate",
    "ConversationRouteCreateBody",
    "ConversationTargetKind",
    "ConversationTurnRef",
    "CrossTargetMergeError",
    "DeliveryReceipt",
    "InboundMediaKind",
    "InboundRejectionReason",
    "MultichannelDisabledError",
    "NotLinkedError",
    "OverlapPolicy",
    "PairCodeInvalidError",
    "Person",
    "PersonAddress",
    "ReplyTexts",
    "ReplyTo",
    "ReplyToStatus",
    "RouteReplyExpr",
    "RouteStartExpr",
    "TargetBindValidator",
    "TargetConversationConfig",
    "ThreadQueueOverflowError",
    "TurnSupersededError",
    "channel_door",
    "conversation_door_kind",
    "current_conversation_turn",
    "door_channel",
    "joined_answer_text",
    "reset_conversation_turn",
    "route_door_tag",
    "set_conversation_turn",
    "validate_bounded_object",
    "validate_entry_params",
    "validate_inbound_form",
]
