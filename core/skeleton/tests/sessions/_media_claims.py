"""The claims the media door's metadata store keeps on a media."""

from __future__ import annotations

from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore, MediaClaim


async def claims_of(store: InboundMediaMetaStore, media_id: str) -> tuple[MediaClaim, ...]:
    meta = await store.get(media_id)
    assert meta is not None
    return meta.claims
