"""An input's attachments admitted as the input act takes them, then bound; an image refused for a kind reading none.

An HTTP input's attachment is a pending media of the media door the caller owns, bound to the input:
its life is then the input's record's, and an input whose bind or write fails returns what it bound to
pending. A route-delivered input's attachment a channel's ingest already bound to its message stays
the message's, the input holding its id.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.interactions import MediaKind, MediaNotFoundError
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_ingest import bind_media_to_input
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.kind_registry import kind_reads_images


def _unknown(media_id: str) -> BadRequestError:
    return BadRequestError(f"media {media_id} is unknown, expired or not yours")


async def _usable(media_id: str, principal: str, *, route_delivered: bool) -> InboundMediaMeta:
    meta = await get_conversations_manager().media_meta.get(media_id)
    if meta is None:
        raise _unknown(media_id)
    if meta.pending and meta.owner_principal == principal:
        return meta
    if route_delivered and not meta.pending and meta.owner_principal is None:
        return meta
    raise _unknown(media_id)


async def admit_input_media(
    record: SessionRecord, media_ids: Sequence[str], *, principal: str, route_delivered: bool
) -> list[InboundMediaMeta]:
    """Each attachment as the input act takes it; refuse one not ``principal``'s and an image for an imageless kind."""
    metas = [await _usable(media_id, principal, route_delivered=route_delivered) for media_id in media_ids]
    if not kind_reads_images(record.kind) and any(meta.kind is MediaKind.IMAGE for meta in metas):
        raise BadRequestError(f"kind {record.kind} accepts no images")
    return metas


async def bind_input_media(
    record: SessionRecord, input_id: str, media_ids: Sequence[str], *, principal: str, route_delivered: bool
) -> None:
    """Admit each attachment (:func:`admit_input_media`), then bind each pending one to ``input_id``."""
    for meta in await admit_input_media(record, media_ids, principal=principal, route_delivered=route_delivered):
        if meta.pending:
            try:
                await bind_media_to_input(meta.media_id, principal=principal, input_id=input_id)
            except MediaNotFoundError as exc:
                raise _unknown(meta.media_id) from exc


__all__ = ["admit_input_media", "bind_input_media"]
