"""The media a route's record names, its message's attachments and its answer's files, and the record's claim of them.

An item whose url is a served reference of this deployment names a media of the platform, which the route's record of
an api door message, an answer or a send claims around its write by the media claim rule. Any other url of an api
door message reaches a tool target as it is; an agent or a session target takes only a media of the platform, so the
write naming another url is refused. An answer or a send carries any other url to the channel as it is.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Final

from tai42_contract.conversations import AnswerPart, ConversationRoute
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, FormPage, MediaItem, MediaKind

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, MemoryRole
from tai42_skeleton.interactions.record_media_claims import claimed_record_media
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.operations.errors import BadRequestError

ROUTE_RECORD_MEDIA_KIND: Final = "route-record"


def parts_media(parts: Sequence[AnswerPart] | None) -> list[MediaItem]:
    """The media the answer ``parts`` carry: each part's files, its header and the stored pictures of its form."""
    items: list[MediaItem] = []
    for part in parts or []:
        items += part.media or []
        if part.header is not None:
            items.append(part.header)
        items += form_pictures(part.pages)
    return items


def form_pictures(pages: Sequence[FormPage] | None) -> list[MediaItem]:
    """The pictures of a form's ``pages`` that name a media of this platform, each by its relative served reference.

    A picture by value or by another url names no media, and neither does one a reaction fills while the form is open.
    """
    return [
        MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{media_id}")
        for page in pages or []
        for block in page.display_blocks
        if block.src is not None and (media_id := deployment_media_id(block.src)) is not None
    ]


def record_media(record: ConversationRecord, role: MemoryRole) -> list[MediaItem]:
    """The media of the record's message ``role`` said: a ``user``'s attachments, an ``assistant``'s answer parts."""
    return list(record.inbound_attachments or []) if role == "user" else parts_media(record.answer_parts)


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


def named_media_ids(items: Sequence[MediaItem]) -> list[str]:
    """The media ids ``items`` name on this platform, each once, for the record of their message to claim."""
    return list(dict.fromkeys(media_id for item in items if (media_id := deployment_media_id(item.url)) is not None))


def claimed_message_media(
    media_ids: Sequence[str], *, message_id: str, principal: str | None
) -> AbstractAsyncContextManager[None]:
    """Claim each media for the route's record of ``message_id`` around its write."""
    return claimed_record_media(ROUTE_RECORD_MEDIA_KIND, message_id, media_ids, principal=principal)


async def record_names_media(
    question_media: Callable[[str], Awaitable[list[MediaItem]]], message_id: str, media_id: str
) -> bool:
    """Whether the written route record ``message_id`` names ``media_id``.

    It names its message's attachments, its answer's media and, for the send of an ask, the media of the question it
    carries out, which ``question_media`` reads by the ask's id: a form sent as a link to its question card leaves
    its pictures to the stored question alone.
    """
    record = await cache.get_conversations_manager().records.get_record(message_id)
    if record is None:
        return False
    if media_id in named_media_ids([*record_media(record, "user"), *record_media(record, "assistant")]):
        return True
    return record.ask is not None and media_id in named_media_ids(await question_media(record.ask.interaction_id))


__all__ = [
    "ROUTE_RECORD_MEDIA_KIND",
    "claimed_message_media",
    "form_pictures",
    "message_media_ids",
    "named_media_ids",
    "parts_media",
    "record_media",
    "record_names_media",
]
