"""The input's attachments bound to it before its write, and an image refused where the kind reads none.

An HTTP input's attachment is a pending media of the media door the caller owns, bound to the input:
its life is then the input's record's, and an input whose write fails releases what it bound. A
route-delivered input's attachment a channel's ingest already bound to its message stays the
message's, the input holding its id.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.interactions import MediaKind, MediaNotFoundError
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_ingest import bind_media_to_input, release_media_of_input
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions.kind_registry import installed_kind
from tai42_skeleton.operations.sessions.session_views import caller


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


async def bind_input_media(
    record: SessionRecord, input_id: str, media_ids: Sequence[str], *, route_delivered: bool
) -> None:
    """Bind each attachment to the input ``input_id``; refuse one not the caller's and an image the kind reads not."""
    if not media_ids:
        return
    principal = caller()
    metas = [await _usable(media_id, principal, route_delivered=route_delivered) for media_id in media_ids]
    installed = installed_kind(record.kind)
    reads_images = installed is not None and installed.kind.capabilities.images
    if not reads_images and any(meta.kind is MediaKind.IMAGE for meta in metas):
        raise BadRequestError(f"kind {record.kind} accepts no images")
    for meta in metas:
        if meta.pending:
            try:
                await bind_media_to_input(meta.media_id, principal=principal, input_id=input_id)
            except MediaNotFoundError as exc:
                raise _unknown(meta.media_id) from exc


async def release_input_media(input_id: str, media_ids: Sequence[str]) -> None:
    """Make every media the input ``input_id`` owns due for the media retention reaper."""
    for media_id in media_ids:
        await release_media_of_input(media_id, input_id=input_id)


__all__ = ["bind_input_media", "release_input_media"]
