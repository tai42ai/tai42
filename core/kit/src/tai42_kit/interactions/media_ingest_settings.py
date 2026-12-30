"""``MEDIA_INGEST_*``: which files the served-media ingestion accepts, and how large.

Byte caps and MIME allowlists are SETTINGS, not wire constants: ingested bytes never ride the wire
(they are fetched/uploaded, then served by reference), so their bounds depend on the deployment's
storage quota. A body over its sniffed kind's cap is rejected loudly mid-stream, never truncated.

A thing that receives media may set its own value over each of them (:class:`MediaIngestOwn`).
"""

from __future__ import annotations

from typing import Self

import filetype
from pydantic import Field, model_validator
from pydantic.config import JsonDict
from pydantic_settings import SettingsConfigDict
from tai42_contract.interactions.models import MediaKind

from tai42_kit.settings import TaiBaseSettings, own_model_of, own_over, settings_cache

# The mark of a field a channel connection or a web chat may set its own value for.
_OWN_OF_WHAT_RECEIVES_MEDIA: JsonDict = {"own_of": "channel connection or web chat"}

# The ISO base media file format brands that name a MIME by all 4 bytes; ``M4V ``/``M4A ``/``qt  ``
# carry a trailing space to a full 4 bytes.
ISOBMFF_EXACT_BRAND_MIMES: dict[bytes, str] = {
    b"mp41": "video/mp4",
    b"mp42": "video/mp4",
    b"isom": "video/mp4",
    b"avc1": "video/mp4",
    b"M4V ": "video/mp4",
    b"M4A ": "audio/mp4",
    b"qt  ": "video/quicktime",
}

# Every MIME an ISOBMFF brand names; ``3gp*``/``3g2*`` match any 4th byte.
ISOBMFF_BRAND_MIMES: frozenset[str] = frozenset({"video/3gpp", "video/3gpp2", *ISOBMFF_EXACT_BRAND_MIMES.values()})


def _none_sniff_documents_are_allowed(settings: MediaIngestSettings) -> MediaIngestSettings:
    """``settings``; raises where a None-sniff document type is not itself on the document allowlist."""
    stray = settings.document_none_sniff_mime_allowlist - settings.document_mime_allowlist
    if stray:
        raise ValueError(
            f"MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST entries must be on the document allowlist, "
            f"got off-list {sorted(stray)}"
        )
    return settings


def _binary_types_are_sniffable(settings: MediaIngestSettings) -> MediaIngestSettings:
    """``settings``; raises where an image/audio/video type is one no content can be identified as.

    A type in neither ``filetype`` 1.2.0's registry nor the ISOBMFF brand table would be silently
    rejected on every upload: the positive-sniff requirement can never be met.
    """
    identifiable = {t.mime for t in filetype.TYPES} | ISOBMFF_BRAND_MIMES
    for kind, allowlist in (
        ("image", settings.image_mime_allowlist),
        ("audio", settings.audio_mime_allowlist),
        ("video", settings.video_mime_allowlist),
    ):
        for mime in allowlist:
            if mime not in identifiable:
                raise ValueError(
                    f"MEDIA_INGEST allowlisted {kind} type {mime!r} is identifiable by neither "
                    "filetype 1.2.0 nor the ISOBMFF brand matcher"
                )
    return settings


def _of_ingested_kind[T](kind: MediaKind, by_kind: dict[MediaKind, T], what: str) -> T:
    if kind not in by_kind:
        raise ValueError(
            f"no ingest {what} for media kind {kind.value!r} — only image/audio/video/document are ingested"
        )
    return by_kind[kind]


class MediaIngestSettings(TaiBaseSettings):
    """``MEDIA_INGEST_*`` per-kind byte caps and MIME allowlists for served-media ingestion."""

    model_config = SettingsConfigDict(env_prefix="MEDIA_INGEST_")

    max_image_bytes: int = Field(
        default=8 * 1024 * 1024,
        gt=0,
        description="Largest image, in bytes, accepted for ingestion; a larger body is refused mid-stream.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    max_audio_bytes: int = Field(
        default=16 * 1024 * 1024,
        gt=0,
        description="Largest audio file, in bytes, accepted for ingestion; a larger body is refused mid-stream.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    max_video_bytes: int = Field(
        default=25 * 1024 * 1024,
        gt=0,
        description="Largest video, in bytes, accepted for ingestion; a larger body is refused mid-stream.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    max_document_bytes: int = Field(
        default=25 * 1024 * 1024,
        gt=0,
        description="Largest document, in bytes, accepted for ingestion; a larger body is refused mid-stream.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )

    # Active/renderable content (svg/html/xhtml/xml/script) is ABSENT from every default and must
    # never be added — it is never served inline.
    image_mime_allowlist: frozenset[str] = Field(
        default=frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"}),
        description=(
            "Image types accepted for upload, as MIME types; a value replaces the whole list. Never add "
            "active content such as SVG."
        ),
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    audio_mime_allowlist: frozenset[str] = Field(
        default=frozenset({"audio/ogg", "audio/mpeg", "audio/mp4", "audio/aac", "audio/amr"}),
        description="Audio types accepted for upload, as MIME types; a value replaces the whole list.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    video_mime_allowlist: frozenset[str] = Field(
        default=frozenset({"video/mp4", "video/3gpp", "video/quicktime"}),
        description="Video types accepted for upload, as MIME types; a value replaces the whole list.",
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    document_mime_allowlist: frozenset[str] = Field(
        default=frozenset(
            {
                "application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "text/plain",
                "text/csv",
            }
        ),
        description=(
            "Document types accepted for upload, as MIME types; a value replaces the whole list. "
            "Never add active content such as HTML or XML."
        ),
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )
    document_none_sniff_mime_allowlist: frozenset[str] = Field(
        default=frozenset({"text/plain", "text/csv"}),
        description=(
            "Document types accepted even when the file's content cannot identify its type, such as plain text; every "
            "entry must also be on the document list."
        ),
        json_schema_extra=_OWN_OF_WHAT_RECEIVES_MEDIA,
    )

    def cap_for(self, kind: MediaKind) -> int:
        """The per-kind byte cap for a sniffed ``kind`` (image/audio/video/document)."""
        caps = {
            MediaKind.IMAGE: self.max_image_bytes,
            MediaKind.AUDIO: self.max_audio_bytes,
            MediaKind.VIDEO: self.max_video_bytes,
            MediaKind.DOCUMENT: self.max_document_bytes,
        }
        return _of_ingested_kind(kind, caps, "cap")

    @property
    def max_cap(self) -> int:
        """The largest per-kind cap — the pre-read worst case when the kind is not yet known."""
        return max(self.max_image_bytes, self.max_audio_bytes, self.max_video_bytes, self.max_document_bytes)

    def allowlist_for(self, kind: MediaKind) -> frozenset[str]:
        """The per-kind MIME allowlist for a sniffed ``kind`` (image/audio/video/document)."""
        lists = {
            MediaKind.IMAGE: self.image_mime_allowlist,
            MediaKind.AUDIO: self.audio_mime_allowlist,
            MediaKind.VIDEO: self.video_mime_allowlist,
            MediaKind.DOCUMENT: self.document_mime_allowlist,
        }
        return _of_ingested_kind(kind, lists, "allowlist")

    @model_validator(mode="after")
    def _none_sniff_documents_on_the_document_allowlist(self) -> Self:
        _none_sniff_documents_are_allowed(self)
        return self

    @model_validator(mode="after")
    def _every_binary_type_sniffable(self) -> Self:
        _binary_types_are_sniffable(self)
        return self


@settings_cache
def media_ingest_settings() -> MediaIngestSettings:
    """The cached :class:`MediaIngestSettings` for this process."""
    return MediaIngestSettings()


class MediaIngestOwn(own_model_of(MediaIngestSettings), title="Media"):
    """The media caps and allowlists a thing sets for itself; one left unset is the installation's."""


def media_ingest_over(own: MediaIngestOwn | None) -> MediaIngestSettings:
    """The installation's media caps and allowlists with the values ``own`` sets laid over them."""
    return own_over(media_ingest_settings(), own)


def media_ingest_own_checked(own: MediaIngestOwn | None) -> MediaIngestSettings:
    """:func:`media_ingest_over`, the values ``own`` sets held to the rules of the media settings.

    Raises ``ValueError``, in the rule's own words, where one breaks a rule.
    """
    settings = media_ingest_over(own)
    if own is not None and dict(own)["document_none_sniff_mime_allowlist"] is not None:
        _none_sniff_documents_are_allowed(settings)
    return _binary_types_are_sniffable(settings)
