"""An input's media taken by the media claim rule around its record's write; an image refused for a kind reading none.

A media a step of an input's shaping (a start program, a binding's injection) adds is admitted only where the
platform holds it, and claimed by nothing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager

from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.interactions.held_media import admit_added_media, refuse_added_pending_media
from tai42_skeleton.interactions.record_media_claims import claimed_record_media
from tai42_skeleton.interactions.served_media import outbound_media_ids
from tai42_skeleton.sessions.input_content import InputContentRefusedError
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND
from tai42_skeleton.sessions.kind_registry import kind_reads_images


def refuse_unread_images(session_kind: str, kinds: Collection[MediaKind]) -> None:
    """Refuse an image among the media of ``kinds`` for a session of ``session_kind`` where its kind reads none."""
    if MediaKind.IMAGE in kinds and not kind_reads_images(session_kind):
        raise InputContentRefusedError(f"kind {session_kind} accepts no images")


async def admit_step_media(shaped: ShapedInput, *, principal: str, admitted: Collection[str] = ()) -> list[MediaKind]:
    """The kind of each media a step adds to ``shaped``, admitted by the one hold rule (:func:`admit_added_media`).

    An attachment ``admitted`` holds is the input's own and not admitted here; a pending upload a line of ``unseen``
    names is refused as an added attachment is.
    """
    kinds = [
        await admit_added_media(media_id, principal=principal)
        for media_id in shaped.attachments
        if media_id not in admitted
    ]
    for media_id in dict.fromkeys(media_id for line in shaped.unseen for media_id in line.attachments):
        await refuse_added_pending_media(media_id, principal=principal)
    return kinds


async def refuse_unread_attachments(session_kind: str, media_ids: Sequence[str]) -> None:
    """Refuse an image among ``media_ids`` for a session of ``session_kind`` where its kind reads none."""
    if media_ids and not kind_reads_images(session_kind):
        store = get_conversations_manager().media_meta
        stored = {media_id: await store.get(media_id) for media_id in media_ids}
        kinds = [meta.kind for meta in stored.values() if meta is not None]
        if await outbound_media_ids([media_id for media_id, meta in stored.items() if meta is None]):
            kinds.append(MediaKind.IMAGE)
        refuse_unread_images(session_kind, kinds)


@asynccontextmanager
async def claimed_input_media(
    record: SessionRecord, input_id: str, media_ids: Sequence[str], *, principal: str
) -> AsyncIterator[None]:
    """Claim each attachment for the input ``input_id`` of ``record``'s session around the input's write.

    An image where the session's kind reads none refuses the write before any claim.
    """
    await refuse_unread_attachments(record.kind, media_ids)
    async with claimed_record_media(INPUT_MEDIA_KIND, input_id, media_ids, principal=principal):
        yield


__all__ = [
    "admit_step_media",
    "claimed_input_media",
    "refuse_unread_attachments",
    "refuse_unread_images",
]
