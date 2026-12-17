"""The api door message's attachments: the media of this platform they name, claimed by the route's record.

An attachment whose url is a served reference of this deployment names a media of the platform, which the route's
record of the message claims around its write by the media claim rule. Any other url reaches a tool target as it is;
an agent or a session target takes only a media of the platform, so the write naming another url is refused.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Final

from tai42_contract.conversations import ConversationRoute
from tai42_contract.interactions import MediaItem

from tai42_skeleton.conversations import cache
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.input_media import claimed_record_media

ROUTE_RECORD_MEDIA_KIND: Final = "route-record"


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


def claimed_message_media(
    media_ids: Sequence[str], *, message_id: str, principal: str
) -> AbstractAsyncContextManager[None]:
    """Claim each media for the route's record of ``message_id`` around its write; it reaches no session there."""
    return claimed_record_media(None, ROUTE_RECORD_MEDIA_KIND, message_id, media_ids, principal=principal)


async def record_names_media(message_id: str, media_id: str) -> bool:
    """Whether the written route record ``message_id`` names ``media_id`` among its message's attachments."""
    record = await cache.get_conversations_manager().records.get_record(message_id)
    if record is None:
        return False
    return any(deployment_media_id(item.url) == media_id for item in record.inbound_attachments or [])


__all__ = ["ROUTE_RECORD_MEDIA_KIND", "claimed_message_media", "message_media_ids", "record_names_media"]
