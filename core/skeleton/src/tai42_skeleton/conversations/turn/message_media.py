"""The media a route's record names, its message's attachments and its answer's files, and a person's claim of them.

An item whose url is a served reference of this deployment names a media of the platform, which the route's record of
an api door message or of an operator's send claims around its write by the media claim rule. Any other url of an api
door message reaches a tool target as it is; an agent or a session target takes only a media of the platform, so the
write naming another url is refused. An operator's send carries any other url to the channel as it is.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Final

from tai42_contract.conversations import AnswerPart, ConversationRoute
from tai42_contract.interactions import MediaItem

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, MemoryRole
from tai42_skeleton.interactions.record_media_claims import claimed_record_media
from tai42_skeleton.interactions.served_media import outbound_media_ids
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.operations.errors import BadRequestError

ROUTE_RECORD_MEDIA_KIND: Final = "route-record"


def _parts_media(parts: Sequence[AnswerPart] | None) -> list[MediaItem]:
    items: list[MediaItem] = []
    for part in parts or []:
        items += part.media or []
        if part.header is not None:
            items.append(part.header)
    return items


def record_media(record: ConversationRecord, role: MemoryRole) -> list[MediaItem]:
    """The media of the record's message ``role`` said: a ``user``'s attachments, an ``assistant``'s answer parts."""
    return list(record.inbound_attachments or []) if role == "user" else _parts_media(record.answer_parts)


def message_media_ids(route: ConversationRoute, attachments: Sequence[MediaItem] | None) -> list[str]:
    """The media ids ``attachments`` name on this platform; on an agent or a session target, another url refuses."""
    media_ids: list[str] = []
    for index, item in enumerate(attachments or []):
        media_id = deployment_media_id(item.url)
        if media_id is not None:
            media_ids.append(media_id)
        elif route.target_kind != "tool":
            raise BadRequestError(
                f"attachment {index} is no media of this platform: an agent or a session target takes only a media "
                "of this platform, named by its served reference — an upload of POST /api/media or a media the "
                "platform already holds",
                extra={"field": "attachments"},
            )
    return media_ids


async def sent_media_ids(parts: Sequence[AnswerPart] | None) -> list[str]:
    """The media ids the parts of an operator's send name on this platform, for its record to claim.

    An id the outbound store holds is left out: that store's media is owned by no record and lives its own life.
    """
    named = [media_id for item in _parts_media(parts) if (media_id := deployment_media_id(item.url)) is not None]
    outbound = await outbound_media_ids(named)
    return [media_id for media_id in named if media_id not in outbound]


def claimed_message_media(
    media_ids: Sequence[str], *, message_id: str, principal: str
) -> AbstractAsyncContextManager[None]:
    """Claim each media for the route's record of ``message_id`` around its write."""
    return claimed_record_media(ROUTE_RECORD_MEDIA_KIND, message_id, media_ids, principal=principal)


async def record_names_media(message_id: str, media_id: str) -> bool:
    """Whether the written route record ``message_id`` names ``media_id``: an attachment, or a file of its answer."""
    record = await cache.get_conversations_manager().records.get_record(message_id)
    if record is None:
        return False
    items = [*record_media(record, "user"), *record_media(record, "assistant")]
    return any(deployment_media_id(item.url) == media_id for item in items)


__all__ = [
    "ROUTE_RECORD_MEDIA_KIND",
    "claimed_message_media",
    "message_media_ids",
    "record_media",
    "record_names_media",
    "sent_media_ids",
]
