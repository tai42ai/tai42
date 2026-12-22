"""A media admitted only where the platform holds it, claimed by nothing: what a step or a recordless send may name.

A media is held where a written record owns it, its horizon ahead, or the outbound store holds it, living its own
life. A start program or a binding's injection adds only such a media, and a send that writes no record names only
such a media: neither has a record to own a pending upload.
"""

from __future__ import annotations

import time

from tai42_contract.interactions import MediaKind

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_claims import (
    MediaRefusedError,
    media_horizon,
    media_refusal,
    own_pending_upload,
    read_settled_media,
)
from tai42_skeleton.interactions.served_media import outbound_media_ids

_STEP_ADDS = "a start program and a state binding add only a media a record holds"


async def admit_held_media(media_id: str, *, principal: str | None) -> MediaKind:
    """Admit a media a write with no record of its own names; its kind.

    Raises the pending-upload refusal for ``principal``'s own pending upload before its horizon, and the write's
    refusal (:func:`media_refusal`) for any other id not held.
    """
    meta = await read_settled_media(media_id) if get_conversations_manager().durable else None
    if meta is not None and meta.pending:
        raise await _pending_refusal(
            meta, principal, "a send no record is written for names only a media a record holds"
        )
    return await _held_kind(media_id, meta)


async def admit_added_media(media_id: str, *, principal: str) -> MediaKind:
    """Admit a media a start program or a binding's injection adds, the step claiming nothing; its kind.

    Raises the pending-upload refusal for ``principal``'s own pending upload before its horizon, which stays as it
    was, and the write's refusal (:func:`media_refusal`) for any other id not held, an owned one past its horizon (its
    record released it) among them.
    """
    meta = await read_settled_media(media_id)
    if meta is not None and meta.pending:
        raise await _pending_refusal(meta, principal, _STEP_ADDS)
    return await _held_kind(media_id, meta)


async def refuse_added_pending_media(media_id: str, *, principal: str) -> None:
    """Refuse a pending media a step names where no write claims it, as :func:`admit_added_media` does.

    A media the platform holds passes, and so does an id it does not hold, which its reader leaves out.
    """
    meta = await read_settled_media(media_id)
    if meta is not None and meta.pending:
        raise await _pending_refusal(meta, principal, _STEP_ADDS)


async def _held_kind(media_id: str, owned: InboundMediaMeta | None) -> MediaKind:
    if owned is not None:
        horizon = await media_horizon(media_id)
        if horizon is not None and horizon <= time.time():
            raise media_refusal(media_id)
        return owned.kind
    if await outbound_media_ids([media_id]):
        # The outbound store holds images alone.
        return MediaKind.IMAGE
    raise media_refusal(media_id)


async def _pending_refusal(meta: InboundMediaMeta, principal: str | None, rule: str) -> MediaRefusedError:
    if not await own_pending_upload(meta, principal=principal):
        return media_refusal(meta.media_id)
    return MediaRefusedError(
        f"media {meta.media_id} is a pending upload no record holds: {rule} or an image an ask or a notification stored"
    )


__all__ = ["admit_added_media", "admit_held_media", "refuse_added_pending_media"]
