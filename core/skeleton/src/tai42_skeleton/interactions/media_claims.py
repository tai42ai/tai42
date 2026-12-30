"""The one rule every write naming a media takes each id by: a claim per record, settled once its record is written.

A write claims the caller's pending media for its record before the record's write, settles its claims once the
record is written — the first settle makes its record the owner, a later one leaves its record holding the id — and
drops them where it is refused or fails. A media a record owns stays that record's, the writing record holding its
id. Where the ingest meets a pending media holding claims (a read, a claim, a bind, the reaper) it asks each claiming
record's kind, first claim first, whether that record names the media, and settles it to the first that does, so a
written record's media is never read as pending.

A write or a delete that lets go of a media its record owns marks it before the record's write and makes it due once
the write landed. The mark carries a horizon of its own, at which the reaper asks the record's kind whether the
record still names the media: one it names is kept with the record, any other removed, whatever became of the write.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.settings.media_ingest import media_retention_settings

logger = logging.getLogger(__name__)

_ASK_READERS = -3
_REMOVED = -1

REFUSED = -1
"""The code a claim or bind script answers for an id it refuses: unknown, retiring, expired or not the caller's."""


class MediaClaimed(Enum):
    """What a write's claim found: a claim it made, its record's claim already standing, or a media a record owns."""

    STANDING = 0
    MADE = 1
    HELD = 2


class MediaRefusedError(BadRequestError):
    """A write or a step naming a media it cannot take: unknown, expired, not its own, or a step's pending upload."""


@dataclass(frozen=True, slots=True)
class ClaimingKind:
    """A kind of record that claims media: its reader and the life a media it owns takes.

    ``names_media(record_id, media_id)`` answers whether the written record names the media; ``retention_seconds``
    is the horizon a settled media takes from its settle, ``None`` where it lives as long as its record.
    """

    name: str
    names_media: Callable[[str, str], Awaitable[bool]]
    retention_seconds: float | None


_KINDS: dict[str, ClaimingKind] = {}


def register_claiming_kind(kind: ClaimingKind) -> None:
    """Register ``kind``'s reader with the ingest, replacing one registered under its name."""
    _KINDS[kind.name] = kind


def _claiming_kind(name: str) -> ClaimingKind:
    try:
        return _KINDS[name]
    except KeyError:
        raise LookupError(f"a media claim of kind {name!r}, for which no reader is registered") from None


def media_refusal(media_id: str) -> MediaRefusedError:
    """The refusal of a write naming a media it cannot take."""
    return MediaRefusedError(f"media {media_id} is unknown, expired or not yours")


async def claim_media(media_id: str, *, kind: str, record_id: str, principal: str) -> MediaClaimed:
    """Claim ``principal``'s pending media for the record before its write; what the claim found.

    A claim the record already holds (an earlier write of it, unsettled) stands, the write adding none. A media owned
    by a record stays that record's, the writing record holding its id. Raises the write's refusal
    (:func:`media_refusal`) for an id that is unknown, expired (an owned one its record released among them) or
    pending under another owner.
    """
    store = get_conversations_manager().media_meta
    now = time.time()
    horizon = now + media_retention_settings().pending_ttl_seconds

    async def claim(resolved: bool) -> int:
        return await store.claim(
            media_id, kind=kind, record_id=record_id, principal=principal, now=now, horizon=horizon, resolved=resolved
        )

    code = await run_resolving_claims(media_id, claim)
    if code == REFUSED:
        raise media_refusal(media_id)
    try:
        return MediaClaimed(code)
    except ValueError:
        raise RuntimeError(f"media claim script answered {code}") from None


async def run_resolving_claims(media_id: str, run: Callable[[bool], Awaitable[int]]) -> int:
    """The code of a claim or bind script ``run``, run again resolved where it asks the claims' readers first.

    Asked, the pending media is first settled to its first claiming record that is written
    (:func:`settle_written_claims`).
    """
    code = await run(False)
    if code == _ASK_READERS:
        meta = await get_conversations_manager().media_meta.get(media_id)
        if meta is not None:
            await settle_written_claims(meta)
        code = await run(True)
    return code


async def settle_media_claim(media_id: str, *, kind: str, record_id: str) -> None:
    """Settle the written record's claim: the first settle owns the media, a later one leaves the record its id.

    A media already removed leaves the record as written, holding an id the platform no longer holds; logged.
    """
    retention = _claiming_kind(kind).retention_seconds
    horizon = None if retention is None else time.time() + retention
    code = await get_conversations_manager().media_meta.settle(
        media_id, kind=kind, record_id=record_id, horizon=horizon
    )
    if code == _REMOVED:
        logger.warning(
            "media: the %s %s is written naming media %s, which the platform no longer holds", kind, record_id, media_id
        )


async def drop_media_claim(media_id: str, *, kind: str, record_id: str) -> None:
    """Drop the record's claim, its write refused or failed; the media stays its uploader's pending upload."""
    await get_conversations_manager().media_meta.drop(media_id, kind=kind, record_id=record_id)


async def read_settled_media(media_id: str) -> InboundMediaMeta | None:
    """The stored media, a pending one a written record claims settled to that record first; ``None`` where absent."""
    store = get_conversations_manager().media_meta
    meta = await store.get(media_id)
    if meta is not None and await settle_written_claims(meta):
        meta = await store.get(media_id)
    return meta


async def media_horizon(media_id: str) -> float | None:
    """The time the stored media is due for the retention reaper, ``None`` where it lives as long as its record."""
    return await get_conversations_manager().media_meta.score(media_id)


async def own_pending_upload(meta: InboundMediaMeta, *, principal: str | None) -> bool:
    """Whether the media is ``principal``'s own pending upload, its horizon ahead: one its claim or its bind takes."""
    if not meta.pending or meta.retiring or principal is None or meta.owner_principal != principal:
        return False
    horizon = await media_horizon(meta.media_id)
    return horizon is not None and horizon >= time.time()


async def settle_written_claims(meta: InboundMediaMeta) -> bool:
    """Settle a pending media to the first claiming record that names it; whether one did."""
    if not meta.pending or meta.retiring:
        return False
    for claim in meta.claims:
        if await _claiming_kind(claim.kind).names_media(claim.record_id, meta.media_id):
            await settle_media_claim(meta.media_id, kind=claim.kind, record_id=claim.record_id)
            return True
    return False


async def let_go_owned_media(media_id: str, *, kind: str, record_id: str) -> None:
    """Mark the media the record owns let go, before the write that no longer names it; another record's is left."""
    horizon = time.time() + media_retention_settings().pending_ttl_seconds
    await get_conversations_manager().media_meta.let_go(media_id, kind=kind, record_id=record_id, horizon=horizon)


async def keep_named_media(media_id: str) -> None:
    """Return a let-go media to its record's own life where that record still names it; any other stays let go."""
    store = get_conversations_manager().media_meta
    score = await store.score(media_id)
    meta = await store.get(media_id)
    if meta is not None and score is not None:
        await kept_by_its_record(meta, read_score=score)


async def kept_by_its_record(meta: InboundMediaMeta, *, read_score: float) -> bool:
    """Whether the record owning a let-go media still names it, the media then kept with the record.

    ``read_score`` is the media's horizon read before its record is asked: a mark made meanwhile stands.
    """
    if not meta.let_go or meta.bound_record_kind is None or meta.bound_record_id is None:
        return False
    if not await _claiming_kind(meta.bound_record_kind).names_media(meta.bound_record_id, meta.media_id):
        return False
    await get_conversations_manager().media_meta.keep(meta.media_id, read_score=read_score)
    return True


async def release_owned_media(media_id: str, *, kind: str, record_id: str) -> None:
    """Make the media the record owns due for the retention reaper, its one deleter; another record's is left."""
    store = get_conversations_manager().media_meta
    meta = await store.get(media_id)
    if meta is not None and (meta.bound_record_kind, meta.bound_record_id) == (kind, record_id):
        await store.make_due(media_id, now=time.time())


__all__ = [
    "REFUSED",
    "ClaimingKind",
    "MediaClaimed",
    "MediaRefusedError",
    "claim_media",
    "drop_media_claim",
    "keep_named_media",
    "kept_by_its_record",
    "let_go_owned_media",
    "media_horizon",
    "media_refusal",
    "own_pending_upload",
    "read_settled_media",
    "register_claiming_kind",
    "release_owned_media",
    "run_resolving_claims",
    "settle_media_claim",
    "settle_written_claims",
]
