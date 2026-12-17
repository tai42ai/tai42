"""An input's media taken by the media claim rule around its record's write; an image refused for a kind reading none.

An input's record — an input of a session, or the input a schedule or a hook stores — claims each attachment before
its write, drops its claims where the write is refused or fails and settles them once it is written: a pending upload
of the caller is then owned by the record, its life the record's, and a media a record owns stays that record's, the
writing record holding its id. A media a step of an input's shaping (a start program, a binding's injection) adds is
admitted only where a record holds it, and claimed by nothing.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_claims import (
    admit_added_media,
    claim_media,
    drop_media_claim,
    refuse_added_pending_media,
    settle_media_claim,
)
from tai42_skeleton.sessions.input_content import InputContentRefusedError
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND
from tai42_skeleton.sessions.kind_registry import kind_reads_images

logger = logging.getLogger(__name__)


def refuse_unread_images(session_kind: str, metas: Sequence[InboundMediaMeta]) -> None:
    """Refuse an image for a session of ``session_kind`` where its kind reads none."""
    if not kind_reads_images(session_kind) and any(meta.kind is MediaKind.IMAGE for meta in metas):
        raise InputContentRefusedError(f"kind {session_kind} accepts no images")


async def admit_step_media(
    shaped: ShapedInput, *, principal: str, admitted: Collection[str] = ()
) -> list[InboundMediaMeta]:
    """Each media a step adds to ``shaped``, admitted by the one hold rule (:func:`admit_added_media`).

    An attachment ``admitted`` holds is the input's own and not admitted here; a pending upload a line of ``unseen``
    names is refused as an added attachment is.
    """
    metas = [
        await admit_added_media(media_id, principal=principal)
        for media_id in shaped.attachments
        if media_id not in admitted
    ]
    for media_id in dict.fromkeys(media_id for line in shaped.unseen for media_id in line.attachments):
        await refuse_added_pending_media(media_id, principal=principal)
    return metas


async def claim_record_media(
    session_kind: str, kind: str, record_id: str, media_ids: Sequence[str], *, principal: str
) -> list[str]:
    """Claim each of ``media_ids`` for the record before its write; the ids a claim took.

    A media a record owns is held by its id and claimed by none. An image for a session of ``session_kind`` where its
    kind reads none refuses the write before any claim; an id no claim takes refuses it, the claims made dropped.
    """
    if media_ids and not kind_reads_images(session_kind):
        store = get_conversations_manager().media_meta
        refuse_unread_images(
            session_kind, [meta for media_id in media_ids if (meta := await store.get(media_id)) is not None]
        )
    try:
        return [
            media_id
            for media_id in media_ids
            if await claim_media(media_id, kind=kind, record_id=record_id, principal=principal)
        ]
    except BaseException:
        await drop_record_claims(kind, record_id, media_ids)
        raise


async def drop_record_claims(kind: str, record_id: str, media_ids: Sequence[str]) -> None:
    """Drop the record's claim on each of ``media_ids``: its write was refused or failed."""
    for media_id in media_ids:
        await drop_media_claim(media_id, kind=kind, record_id=record_id)


async def settle_record_claims(kind: str, record_id: str, claimed: Sequence[str]) -> None:
    """Settle the written record's claim on each of ``claimed``; a settle that fails is logged and the record stands."""
    for media_id in claimed:
        try:
            await settle_media_claim(media_id, kind=kind, record_id=record_id)
        except Exception:
            # The record is written: the ingest settles its claim where it next meets the media.
            logger.exception(
                "sessions: %s %s is written; the settle of its claim on media %s failed", kind, record_id, media_id
            )


@asynccontextmanager
async def claimed_record_media(
    session_kind: str, kind: str, record_id: str, media_ids: Sequence[str], *, principal: str
) -> AsyncIterator[None]:
    """Claim each of ``media_ids`` around the record's write: dropped where it raises, settled once it ends."""
    claimed = await claim_record_media(session_kind, kind, record_id, media_ids, principal=principal)
    try:
        yield
    except BaseException:
        await drop_record_claims(kind, record_id, media_ids)
        raise
    await settle_record_claims(kind, record_id, claimed)


def claimed_input_media(
    record: SessionRecord, input_id: str, media_ids: Sequence[str], *, principal: str
) -> AbstractAsyncContextManager[None]:
    """Claim each attachment for the input ``input_id`` of ``record``'s session around the input's write."""
    return claimed_record_media(record.kind, INPUT_MEDIA_KIND, input_id, media_ids, principal=principal)


__all__ = [
    "admit_step_media",
    "claim_record_media",
    "claimed_input_media",
    "claimed_record_media",
    "drop_record_claims",
    "refuse_unread_images",
    "settle_record_claims",
]
