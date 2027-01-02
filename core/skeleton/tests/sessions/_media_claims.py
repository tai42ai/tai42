"""What the media door's metadata store keeps of a media, and the claims on it."""

from __future__ import annotations

from tai42_skeleton.conversations.media_meta import InboundMediaMeta, InboundMediaMetaStore, MediaClaim


async def meta_of(store: InboundMediaMetaStore, media_id: str) -> InboundMediaMeta:
    meta = await store.get(media_id)
    assert meta is not None
    return meta


async def claims_of(store: InboundMediaMetaStore, media_id: str) -> tuple[MediaClaim, ...]:
    return (await meta_of(store, media_id)).claims
