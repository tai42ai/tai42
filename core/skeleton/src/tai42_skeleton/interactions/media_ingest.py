"""The served-media ingestion chokepoint — ``ingest_media`` and the two-phase ``bind_media``.

ONE seam every byte-ingest door flows through (the channel adapters, the web upload door, the
authenticated media door's ``ingest_principal_media``, whose pending media a write claims). It
caps the read, sniffs the real type and requires its top-level type to agree with the declared one,
enforces the per-kind allowlist against the authoritative sniffed type, sanitises the display
filename, writes the metadata record FIRST and then the blob (record-first,
so a crash leaves a reaper-reachable record, never an untracked orphan), and mints a served
reference. Every failure raises one of the typed :class:`MediaError` subclasses — never a
silent skip.

A media a tool of the deployment made was sent by nobody: ``store_made_media`` keeps it by the same store step,
without the cap, the sniff and the allowlist.
"""

from __future__ import annotations

import hashlib
import mimetypes
import secrets
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import cast

import filetype
from pydantic import BaseModel
from tai42_contract.conversations import InboundMediaKind
from tai42_contract.interactions import (
    MEDIA_FILENAME_MAX_CHARS,
    MEDIA_ROUTE_PREFIX,
    IngestedMedia,
    MediaItem,
    MediaKind,
    MediaOrigin,
    PrincipalMediaOrigin,
)
from tai42_contract.interactions.models.media_errors import (
    MediaError,
    MediaNotFoundError,
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
)
from tai42_kit.interactions import MediaIngestOwn, MediaIngestSettings, media_ingest_over, media_ingest_settings
from tai42_kit.interactions.media_ingest_settings import ISOBMFF_BRAND_MIMES, ISOBMFF_EXACT_BRAND_MIMES
from tai42_kit.net.media_faults import media_rejection_reason
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.channels.inbound_events import emit_inbound_media_ingested, emit_inbound_media_rejected
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import inbound_media_blob_path
from tai42_skeleton.interactions.media_claims import (
    REFUSED,
    media_refusal,
    read_settled_media,
    run_resolving_claims,
)
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.settings.media_ingest import media_retention_settings

# The signature window ``filetype`` reads (``filetype/utils.py:10`` ``_NUM_SIGNATURE_BYTES``); the
# in-seam ISOBMFF matcher bounds its ``ftyp`` box to this window too.
_SNIFF_WINDOW = 8192

# The brands of any MP4, whether it holds sound or video.
_GENERAL_MP4_BRANDS: frozenset[bytes] = frozenset({b"mp41", b"mp42", b"isom"})

# Active/renderable content is never served inline and never on any allowlist; the seam asserts it
# is absent defensively, so a misconfigured allowlist that admitted one still fails loud at ingest.
_ACTIVE_CONTENT_MIMES: frozenset[str] = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/javascript",
        "application/javascript",
        "application/xml",
    }
)


# The type a sender states for a file whose type it does not know.
_UNKNOWN_TYPE_MIME = "application/octet-stream"


class MediaOverCapError(MediaTooLargeError):
    """The media exceeds the byte ``cap`` that applied to it."""

    def __init__(self, message: str, *, cap: int) -> None:
        """Carry the refusal's text and the cap it crossed."""
        super().__init__(message)
        self.cap = cap


class MediaTypeRefusedError(MediaTypeNotAllowedError):
    """The media's type ``mime`` — sniffed, or declared where nothing sniffed — is refused."""

    def __init__(self, message: str, *, mime: str) -> None:
        """Carry the refusal's text and the type it refused."""
        super().__init__(message)
        self.mime = mime


class MediaTypeDisagreesError(MediaTypeRefusedError):
    """The media's ``declared`` type is refused: its content is of another top-level type, ``mime`` as sniffed."""

    def __init__(self, *, declared: str, mime: str) -> None:
        """Carry the declared type and the sniffed one."""
        super().__init__(f"declared media type {declared!r} disagrees with the sniffed type {mime!r}", mime=mime)
        self.declared = declared


def _brand_mime(brand: bytes) -> str | None:
    # One ISOBMFF brand -> a MIME, or None. A trailing compatible brand may be < 4 bytes. It fills the
    # gap ``filetype`` 1.2.0 leaves — its ``M3gp`` matcher compares ``b'ftyp3gp'`` at offset 0 while the
    # ``ftyp`` box sits at offset 4, so a real 3gp sniffs ``None``.
    if len(brand) < 4:
        return None
    if brand[:3] == b"3gp":
        return "video/3gpp"
    if brand[:3] == b"3g2":
        return "video/3gpp2"
    return ISOBMFF_EXACT_BRAND_MIMES.get(brand)


def _isobmff_brands(buffer: bytes) -> list[bytes]:
    # The major brand and the compatible ones of a usable ``ftyp`` box (:func:`_sniff_isobmff`), else none.
    if len(buffer) < 16 or buffer[4:8] != b"ftyp":
        return []
    ftyp_len = int.from_bytes(buffer[0:4], "big")
    if ftyp_len < 16 or ftyp_len > len(buffer) or ftyp_len > _SNIFF_WINDOW:
        return []
    return [buffer[8:12], *(buffer[i : i + 4] for i in range(16, ftyp_len, 4))]


def _brand_names_video(buffer: bytes) -> bool:
    # Whether a brand of the file, the general ones aside, is one of a video type.
    return any(
        (_brand_mime(brand) or "").startswith("video/")
        for brand in _isobmff_brands(buffer)
        if brand not in _GENERAL_MP4_BRANDS
    )


def _sniff_isobmff(buffer: bytes) -> str | None:
    """The MIME an ISO base media file format ``ftyp`` box maps to via its brands, or ``None``.

    Reads the box size at offset 0, the ``ftyp`` type at offset 4, the major brand at offset 8, and
    the compatible brands from offset 16 (ISO/IEC 14496-12, mirroring ``filetype``'s own
    ``IsoBmff._get_ftyp``). Returns ``None`` when the buffer is not an ``ftyp`` box or the declared
    box size is unusable — ``< 16``, larger than the buffer, or larger than the sniff window — so a
    crafted 4 GB box-size field can never drive an unbounded compatible-brand loop.
    """
    for brand in _isobmff_brands(buffer):
        mime = _brand_mime(brand)
        if mime is not None:
            return mime
    return None


def _normalize_mime(declared_mime: str | None) -> str | None:
    # The type the declared content-type states, without its parameters, lower-cased and stripped —
    # or None where it states none, the general type included.
    bare = _bare_mime(declared_mime)
    return None if bare == _UNKNOWN_TYPE_MIME else bare


def _bare_mime(declared_mime: str | None) -> str | None:
    # The declared content-type as written, without its parameters, lower-cased and stripped — or None.
    if declared_mime is None:
        return None
    return declared_mime.split(";", 1)[0].strip().lower() or None


def kind_from_mime(mime: str) -> MediaKind:
    """The media kind an effective MIME derives to (``MediaKind`` has no ``FILE`` member)."""
    top = mime.split("/", 1)[0]
    if top == "image":
        return MediaKind.IMAGE
    if top == "video":
        return MediaKind.VIDEO
    if top == "audio":
        return MediaKind.AUDIO
    return MediaKind.DOCUMENT


def _kind_hint_media_kind(kind_hint: InboundMediaKind | str | None) -> MediaKind | None:
    # The pre-read cap's kind: a hint that maps cleanly to a byte-carrying media kind, else None
    # (worst case). Sticker/file and anything unrecognised fall back to the largest cap.
    if kind_hint is None:
        return None
    value = kind_hint.value if isinstance(kind_hint, InboundMediaKind) else str(kind_hint)
    return {
        "image": MediaKind.IMAGE,
        "video": MediaKind.VIDEO,
        "audio": MediaKind.AUDIO,
        "document": MediaKind.DOCUMENT,
    }.get(value)


def _kind_hint_str(kind_hint: InboundMediaKind | str | None) -> str:
    # The generic kind label the rejection telemetry carries (never participant content).
    if kind_hint is None:
        return ""
    return kind_hint.value if isinstance(kind_hint, InboundMediaKind) else str(kind_hint)


def _truncate_keeping_extension(name: str) -> str:
    # Truncate to ``MEDIA_FILENAME_MAX_CHARS`` preserving a real extension (after the LAST dot,
    # non-empty, dot-free, <= 16 chars); with no usable extension, truncate the whole label.
    if len(name) <= MEDIA_FILENAME_MAX_CHARS:
        return name
    stem, dot, ext = name.rpartition(".")
    if dot and stem and ext and "." not in ext and len(ext) <= 16:
        return f"{stem[: MEDIA_FILENAME_MAX_CHARS - len(ext) - 1]}.{ext}"
    return name[:MEDIA_FILENAME_MAX_CHARS]


def _sanitize_filename(raw: str | None, *, kind: MediaKind, mime: str) -> str:
    """A display filename that always satisfies ``MediaItem._check_filename`` (non-blank, single-line, capped).

    Deletes every control/non-printable character and every whitespace character other than a plain
    space, strips leading/trailing whitespace, truncates preserving the extension, and — when
    the result is blank or the input absent — derives a generic name from the kind + the MIME's
    canonical extension. NEVER raises: a ``ValidationError`` from a ``MediaItem`` built off its
    output is a programming error (a sanitiser bug), not caller input.
    """
    kept = "".join(ch for ch in raw or "" if ch.isprintable() and not (ch.isspace() and ch != " ")).strip()
    if not kept:
        return f"{kind.value}{mimetypes.guess_extension(mime) or ''}"
    return _truncate_keeping_extension(kept)


def _holds_sound(declared: str | None, kind_hint: InboundMediaKind | str | None) -> bool:
    # Whether an MP4 of a general brand, which holds sound or video, is a sound file: its declared
    # type says, else its sender's kind.
    if declared is not None:
        return declared.startswith("audio/")
    return _kind_hint_media_kind(kind_hint) is MediaKind.AUDIO


def _classify(
    buffer: bytes,
    declared_mime: str | None,
    kind_hint: InboundMediaKind | str | None,
    settings: MediaIngestSettings,
) -> tuple[MediaKind, str]:
    # The per-kind sniff policy: image/audio/video REQUIRE a positive sniff whose TOP-LEVEL type
    # agrees with the declared type; the SNIFFED type is authoritative — it is the effective_mime,
    # checked against the allowlist and stored/served as the item's mime; an MP4 of a general brand
    # sniffs as video and is taken as audio/mp4 where it holds sound. A document accepts a
    # positive sniff on the document allowlist, or a None sniff only for the text-like declared
    # types. Returns (kind, effective_mime) or raises MediaTypeNotAllowedError.
    guess = filetype.guess(buffer)
    sniffed_mime = guess.mime if guess is not None else None
    declared = _normalize_mime(declared_mime)
    if sniffed_mime is None and declared in ISOBMFF_BRAND_MIMES:
        sniffed_mime = _sniff_isobmff(buffer)
    elif sniffed_mime == "video/mp4" and not _brand_names_video(buffer) and _holds_sound(declared, kind_hint):
        sniffed_mime = "audio/mp4"

    if sniffed_mime is not None:
        if declared is not None and declared.split("/", 1)[0] != sniffed_mime.split("/", 1)[0]:
            raise MediaTypeDisagreesError(declared=declared, mime=sniffed_mime)
        kind = kind_from_mime(sniffed_mime)
        effective_mime = sniffed_mime
    else:
        # No positive sniff: only a text-like document declared on the None-sniff allowlist is admitted.
        written = _bare_mime(declared_mime)
        if written is None or written not in settings.document_none_sniff_mime_allowlist:
            raise MediaTypeRefusedError(
                f"media of declared type {written!r} did not sniff to an allowed type", mime=written or "unknown"
            )
        kind = MediaKind.DOCUMENT
        effective_mime = written

    if effective_mime in _ACTIVE_CONTENT_MIMES:
        raise MediaTypeRefusedError(
            f"active content type {effective_mime!r} is never served inline", mime=effective_mime
        )
    if effective_mime not in settings.allowlist_for(kind):
        raise MediaTypeRefusedError(
            f"media type {effective_mime!r} is not on the {kind.value} allowlist", mime=effective_mime
        )
    return kind, effective_mime


async def _read_capped(
    source: AsyncIterator[bytes],
    kind_hint: InboundMediaKind | str | None,
    declared_mime: str | None,
    settings: MediaIngestSettings,
) -> tuple[bytearray, MediaKind, str, str]:
    # Stream the source into one buffer under the per-kind cap, sniffing the kind EARLY. The pre-read
    # cap guards the running total until the signature window is buffered (or the source ends), then
    # the SNIFFED kind's cap guards the remainder. Returns (buffer, kind, effective_mime, sha256_hex).
    cap = settings.cap_for(mk) if (mk := _kind_hint_media_kind(kind_hint)) is not None else settings.max_cap
    buffer = bytearray()
    digest = hashlib.sha256()
    classified: tuple[MediaKind, str] | None = None

    async def _read() -> AsyncGenerator[bytes]:
        # Translate a fault raised BY THE SOURCE (a vendor fetch / a torn upload) into the typed
        # MediaSourceReadError; the cap/sniff raises below happen on already-read bytes, outside this.
        # The caller owns ``source`` and closes it; this closes only its own reader.
        try:
            async for chunk in source:
                yield chunk
        except Exception as exc:
            raise MediaSourceReadError(f"media source read failed: {type(exc).__name__}") from exc

    async with aclosing(_read()) as chunks:
        async for chunk in chunks:
            buffer.extend(chunk)
            digest.update(chunk)
            if len(buffer) > cap:
                raise MediaOverCapError(f"media exceeds the {cap}-byte cap", cap=cap)
            if classified is None and len(buffer) >= _SNIFF_WINDOW:
                classified = _classify(bytes(buffer), declared_mime, kind_hint, settings)
                cap = settings.cap_for(classified[0])
                if len(buffer) > cap:
                    raise MediaOverCapError(f"media exceeds the {cap}-byte cap for {classified[0].value}", cap=cap)
    if classified is None:
        classified = _classify(bytes(buffer), declared_mime, kind_hint, settings)
        if len(buffer) > settings.cap_for(classified[0]):
            kind_cap = settings.cap_for(classified[0])
            raise MediaOverCapError(f"media exceeds the {kind_cap}-byte cap for {classified[0].value}", cap=kind_cap)
    kind, effective_mime = classified
    return buffer, kind, effective_mime, digest.hexdigest()


@dataclass(frozen=True, slots=True)
class _MediaOwner:
    """Who owns an ingested media, a channel's visitor or a principal, and the record it belongs to, if any yet."""

    channel_id: str
    participant_identity: str
    record_id: str | None
    principal: str | None = None


def _origin_owner(origin: MediaOrigin | PrincipalMediaOrigin) -> _MediaOwner:
    if isinstance(origin, PrincipalMediaOrigin):
        return _MediaOwner(
            channel_id="", participant_identity="", record_id=origin.record_id, principal=origin.principal
        )
    return _MediaOwner(
        channel_id=origin.channel_id, participant_identity=origin.participant_identity, record_id=origin.message_id
    )


async def _ingest(
    *,
    source: AsyncIterator[bytes],
    kind_hint: InboundMediaKind | str | None,
    declared_mime: str | None,
    filename: str | None,
    declared_size: int | None,
    owner: _MediaOwner,
    settings: MediaIngestSettings,
) -> IngestedMedia:
    """Cap, sniff, allowlist by ``settings``, then persist record-first and mint the served reference for ``owner``."""
    cap = settings.cap_for(mk) if (mk := _kind_hint_media_kind(kind_hint)) is not None else settings.max_cap
    if declared_size is not None and declared_size > cap:
        raise MediaOverCapError(f"declared media size {declared_size} exceeds the {cap}-byte cap", cap=cap)

    buffer, media_kind, effective_mime, sha256_hex = await _read_capped(source, kind_hint, declared_mime, settings)
    return await _store(
        bytes(buffer), sha256_hex=sha256_hex, mime=effective_mime, kind=media_kind, filename=filename, owner=owner
    )


async def _store(
    content: bytes, *, sha256_hex: str, mime: str, kind: MediaKind, filename: str | None, owner: _MediaOwner
) -> IngestedMedia:
    """Persist ``content`` record-first as a media of ``owner`` and mint its served reference; checks nothing of it."""
    sanitized = _sanitize_filename(filename, kind=kind, mime=mime)

    from tai42_skeleton.app import instance

    provider = instance.app.storage.provider
    if provider is None:
        raise MediaStoreUnavailableError("no blob provider is registered — media cannot be stored")

    media_id = secrets.token_urlsafe(32)
    storage_path = inbound_media_blob_path(media_id)
    manager = get_conversations_manager()
    meta_store = manager.media_meta
    pending = owner.record_id is None
    now = time.time()
    expiry_at = now + (
        media_retention_settings().pending_ttl_seconds if pending else manager.settings.answer_retention_ttl_seconds
    )

    await meta_store.put(
        media_id,
        mime=mime,
        size=len(content),
        sha256=sha256_hex,
        filename=sanitized,
        kind=kind,
        storage_path=storage_path,
        pending=pending,
        owner_channel_id=owner.channel_id,
        owner_participant_identity=owner.participant_identity,
        bound_record_id=owner.record_id,
        expiry_at=expiry_at,
        owner_principal=owner.principal,
    )
    try:
        await provider.upload_bytes(storage_path, content, content_type=mime)
    except Exception as exc:
        # The metadata record is LEFT for the reaper to reclaim at its expiry — the seam does no
        # best-effort cleanup (that would make it a second deleter; the reaper is the sole one).
        raise MediaStoreUnavailableError(f"blob store write failed: {type(exc).__name__}") from exc

    item = MediaItem(
        kind=kind,
        url=f"{MEDIA_ROUTE_PREFIX}{media_id}",
        caption=None,
        filename=sanitized if kind is MediaKind.DOCUMENT else None,
    )
    return IngestedMedia(item=item, media_id=media_id, size=len(content), sha256=sha256_hex, mime=mime, pending=pending)


async def ingest_media(
    *,
    source: AsyncIterator[bytes],
    kind_hint: InboundMediaKind | str | None,
    declared_mime: str | None,
    filename: str | None,
    declared_size: int | None,
    origin: MediaOrigin,
    own: BaseModel | None = None,
) -> IngestedMedia:
    """The ingestion chokepoint for a channel's media — cap, sniff, allowlist, record-first persist, served reference.

    The seam trusts its OWN computed content digest (returned as :attr:`IngestedMedia.sha256`). ``own`` is the
    :class:`~tai42_kit.interactions.MediaIngestOwn` of the connection or chat the media came in on, if it has one.
    """
    owner = _origin_owner(origin)
    try:
        ingested = await _ingest(
            source=source,
            kind_hint=kind_hint,
            declared_mime=declared_mime,
            filename=filename,
            declared_size=declared_size,
            owner=owner,
            settings=media_ingest_over(cast("MediaIngestOwn | None", own)),
        )
    except MediaError as exc:
        await emit_inbound_media_rejected(
            channel_id=origin.channel_id,
            participant_identity=origin.participant_identity,
            message_id=origin.message_id,
            kind=_kind_hint_str(kind_hint),
            reason=media_rejection_reason(exc),
        )
        raise
    await emit_inbound_media_ingested(
        channel_id=origin.channel_id,
        participant_identity=origin.participant_identity,
        message_id=origin.message_id,
        media_id=ingested.media_id,
        kind=ingested.item.kind.value,
        size=ingested.size,
        sha256=ingested.sha256,
        mime=ingested.mime,
        pending=ingested.pending,
    )
    return ingested


async def ingest_principal_media(
    *,
    source: AsyncIterator[bytes],
    declared_mime: str | None,
    filename: str | None,
    declared_size: int | None,
    principal: str,
) -> IngestedMedia:
    """Ingest an authenticated caller's upload through the same chokepoint as a PENDING media ``principal`` owns.

    A write of the principal claims it (:mod:`~tai42_skeleton.interactions.media_claims`); unowned, it lives the
    pending life.
    """
    return await _ingest(
        source=source,
        kind_hint=None,
        declared_mime=declared_mime,
        filename=filename,
        declared_size=declared_size,
        owner=_MediaOwner(channel_id="", participant_identity="", record_id=None, principal=principal),
        settings=media_ingest_settings(),
    )


async def store_made_media(content: bytes, *, mime: str, principal: str) -> IngestedMedia:
    """Store what a tool of the deployment made as a PENDING media of the type ``mime`` that ``principal`` owns.

    Its content is neither sniffed nor held against a cap or an allowlist, and no event is announced.
    """
    return await _store(
        content,
        sha256_hex=hashlib.sha256(content).hexdigest(),
        mime=mime,
        kind=kind_from_mime(mime),
        filename=None,
        owner=_MediaOwner(channel_id="", participant_identity="", record_id=None, principal=principal),
    )


async def bind_media(media_id: str, *, origin: MediaOrigin | PrincipalMediaOrigin) -> IngestedMedia:
    """Bind a media to the record ``origin`` names, a visitor's message or a principal's record (the two-phase attach).

    A :class:`MediaOrigin`'s ``message_id`` is REQUIRED. A pending media of the owner ``origin`` names is
    bound and kept for the installation's answer retention; a re-bind to the same record is idempotent. A
    media another record already holds stays that record's, the one named holding its id. A pending media a
    written record claims is first settled to that record
    (:func:`~tai42_skeleton.interactions.media_claims.run_resolving_claims`). Raises
    :class:`MediaNotFoundError` for any other id (unknown / expired / not-owned — one uniform error).
    """
    owner = _origin_owner(origin)
    record_id = owner.record_id
    if record_id is None:
        raise ValueError("bind_media requires origin.message_id")
    manager = get_conversations_manager()
    meta_store = manager.media_meta

    async def bind(resolved: bool) -> int:
        now = time.time()
        return await meta_store.bind(
            media_id,
            record_id=record_id,
            channel_id=owner.channel_id,
            participant_identity=owner.participant_identity,
            principal=owner.principal,
            now=now,
            expiry_at=now + manager.settings.answer_retention_ttl_seconds,
            resolved=resolved,
        )

    if await run_resolving_claims(media_id, bind) == REFUSED:
        raise MediaNotFoundError(f"no pending media {media_id!r} to bind")
    meta = await meta_store.get(media_id)
    if meta is None:
        raise MediaNotFoundError(f"no pending media {media_id!r} to bind")
    item = MediaItem(
        kind=meta.kind,
        url=f"{MEDIA_ROUTE_PREFIX}{media_id}",
        caption=None,
        filename=meta.filename if meta.kind is MediaKind.DOCUMENT else None,
    )
    return IngestedMedia(
        item=item, media_id=media_id, size=meta.size, sha256=meta.sha256, mime=meta.mime, pending=False
    )


def run_upload_origin(principal: str) -> PrincipalMediaOrigin:
    """The origin that gives an upload of ``principal``'s to the run's row, the one the dispatch scope deposited."""
    context = current_state_context()
    run = context.run if context is not None else None
    if run is None:
        raise OperationFailedError("a pending media is bound to the run's row, and this run has none")
    return PrincipalMediaOrigin(principal=principal, record_id=run)


async def bind_run_upload(media_id: str, *, origin: PrincipalMediaOrigin) -> None:
    """Bind a principal's own pending upload to the run ``origin`` names (:func:`run_upload_origin`).

    One a record took meanwhile stays that record's. Any other id is refused
    (:func:`~tai42_skeleton.interactions.media_claims.media_refusal`).
    """
    try:
        await bind_media(media_id, origin=origin)
    except MediaNotFoundError as exc:
        again = await read_settled_media(media_id)
        if again is None or again.pending or again.retiring:
            raise media_refusal(media_id) from exc
