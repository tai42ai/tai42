"""An input's attachments taken by the media claim rule around its write; an image refused for a kind reading none.

The input claims each attachment before its write, drops its claims where the write is refused or fails and settles
them once it is written: a pending upload of the caller is then owned by the input, its life the input's record's,
and a media a record owns stays that record's, the input holding its id. The input act's admission of an input its
route's turn shapes binds no media.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_claims import claim_media, drop_media_claim, media_refusal, settle_media_claim
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND
from tai42_skeleton.sessions.kind_registry import kind_reads_images

logger = logging.getLogger(__name__)


def _refuse_images(record: SessionRecord, metas: Sequence[InboundMediaMeta]) -> None:
    if not kind_reads_images(record.kind) and any(meta.kind is MediaKind.IMAGE for meta in metas):
        raise BadRequestError(f"kind {record.kind} accepts no images")


async def _usable(media_id: str, principal: str) -> InboundMediaMeta:
    meta = await get_conversations_manager().media_meta.get(media_id)
    if meta is None:
        raise media_refusal(media_id)
    if meta.pending and meta.owner_principal == principal:
        return meta
    if not meta.pending and meta.owner_principal is None:
        return meta
    raise media_refusal(media_id)


async def admit_input_media(
    record: SessionRecord, media_ids: Sequence[str], *, principal: str
) -> list[InboundMediaMeta]:
    """Each attachment of a shaped input as the input act takes it; refuse one not ``principal``'s and an image."""
    metas = [await _usable(media_id, principal) for media_id in media_ids]
    _refuse_images(record, metas)
    return metas


@asynccontextmanager
async def claimed_input_media(
    record: SessionRecord, input_id: str, media_ids: Sequence[str], *, principal: str
) -> AsyncIterator[None]:
    """Claim each attachment for ``input_id`` around the input's write: dropped where it raises, settled once it ends.

    An image for a kind reading none, and an id no claim takes, refuse the write before it runs.
    """
    if media_ids and not kind_reads_images(record.kind):
        store = get_conversations_manager().media_meta
        _refuse_images(record, [meta for media_id in media_ids if (meta := await store.get(media_id)) is not None])
    claimed: list[str] = []
    try:
        claimed.extend(
            [
                media_id
                for media_id in media_ids
                if await claim_media(media_id, kind=INPUT_MEDIA_KIND, record_id=input_id, principal=principal)
            ]
        )
        yield
    except BaseException:
        for media_id in media_ids:
            await drop_media_claim(media_id, kind=INPUT_MEDIA_KIND, record_id=input_id)
        raise
    for media_id in claimed:
        try:
            await settle_media_claim(media_id, kind=INPUT_MEDIA_KIND, record_id=input_id)
        except Exception:
            # The input is written: the ingest settles its claim where it next meets the media.
            logger.exception(
                "sessions: input %s is written; the settle of its claim on media %s failed", input_id, media_id
            )


__all__ = ["admit_input_media", "claimed_input_media"]
