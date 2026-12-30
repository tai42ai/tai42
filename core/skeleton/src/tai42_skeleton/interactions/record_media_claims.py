"""A record's media taken by the media claim rule around its write, for every record kind that claims media.

The write claims each media its record names before the record is written, drops the claims it made where the write
is refused or fails (a claim its record's earlier written definition left unsettled stands) and settles its record's
claims once it is written: a pending upload of the caller is then owned by the record, kept as its kind sets, and a
media a record owns stays that record's, the writing record holding its id. A media the outbound store holds is owned
by no record and lives its own life, the writing record holding its id.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from tai42_skeleton.interactions.held_media import admit_held_media
from tai42_skeleton.interactions.media_claims import (
    MediaClaimed,
    MediaRefusedError,
    claim_media,
    drop_media_claim,
    settle_media_claim,
)
from tai42_skeleton.interactions.served_media import outbound_media_ids
from tai42_skeleton.operations.errors import NotSupportedError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RecordClaims:
    """A write's claims for its record: those it ``made``, and every claim of its record it ``settles`` once written."""

    made: tuple[str, ...] = ()
    settles: tuple[str, ...] = ()


async def claim_record_media(
    kind: str, record_id: str, media_ids: Sequence[str], *, principal: str | None
) -> RecordClaims:
    """Claim each of ``media_ids`` for the record before its write; the claims it made and those it settles.

    A media a record owns, or the outbound store holds, is held by its id and claimed by none; a claim the record
    already holds stands. Any other id no claim takes refuses the write, the claims made dropped. With no
    ``principal`` the write has no upload of its own and takes a held media only.
    """
    made: list[str] = []
    settles: list[str] = []
    try:
        for media_id in media_ids:
            claimed = await _claim_or_hold(media_id, kind=kind, record_id=record_id, principal=principal)
            if claimed is MediaClaimed.MADE:
                made.append(media_id)
            if claimed is not MediaClaimed.HELD:
                settles.append(media_id)
    except BaseException:
        await drop_record_claims(kind, record_id, RecordClaims(made=tuple(made)))
        raise
    return RecordClaims(made=tuple(made), settles=tuple(settles))


async def _claim_or_hold(media_id: str, *, kind: str, record_id: str, principal: str | None) -> MediaClaimed:
    if principal is None:
        await admit_held_media(media_id, principal=None)
        return MediaClaimed.HELD
    try:
        return await claim_media(media_id, kind=kind, record_id=record_id, principal=principal)
    except (MediaRefusedError, NotSupportedError):
        # A deployment with no conversations store has no upload to claim, and still holds what the outbound store does.
        if await outbound_media_ids([media_id]):
            return MediaClaimed.HELD
        raise


async def drop_record_claims(kind: str, record_id: str, claims: RecordClaims) -> None:
    """Drop each claim the write made, its record not written; a drop that fails is logged and the others are tried."""
    for media_id in claims.made:
        try:
            await drop_media_claim(media_id, kind=kind, record_id=record_id)
        except Exception:
            # The claim left names a record that does not name the media: no read settles it, it keeps no other record
            # from claiming the media, and it goes with the media at the horizon the claim set.
            logger.exception(
                "media: the %s %s is not written; the drop of its claim on media %s failed", kind, record_id, media_id
            )


async def settle_record_claims(kind: str, record_id: str, claims: RecordClaims) -> None:
    """Settle each claim of the written record; a settle that fails is logged and the record stands."""
    for media_id in claims.settles:
        try:
            await settle_media_claim(media_id, kind=kind, record_id=record_id)
        except Exception:
            # The record is written: the ingest settles its claim where it next meets the media.
            logger.exception(
                "media: the %s %s is written; the settle of its claim on media %s failed", kind, record_id, media_id
            )


@asynccontextmanager
async def claimed_record_media(
    kind: str, record_id: str, media_ids: Sequence[str], *, principal: str | None
) -> AsyncIterator[None]:
    """Claim each of ``media_ids`` around the record's write: those made dropped where it raises, settled once done."""
    claims = await claim_record_media(kind, record_id, media_ids, principal=principal)
    try:
        yield
    except BaseException:
        await drop_record_claims(kind, record_id, claims)
        raise
    await settle_record_claims(kind, record_id, claims)


__all__ = [
    "RecordClaims",
    "claim_record_media",
    "claimed_record_media",
    "drop_record_claims",
    "settle_record_claims",
]
