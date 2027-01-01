"""The formats a person may choose for a conversion, and the words a format is read by."""

from __future__ import annotations

from typing import Final

from tai42_contract.interactions import MediaKind
from tai42_contract.media_formats import MEDIA_FORMAT_LABELS, MediaFormat
from tai42_kit.interactions import media_ingest_settings

from tai42_skeleton.interactions.media_ingest import kind_from_mime

#: The format of a plain text, offered whatever the deployment accepts.
TEXT_FORMAT: Final = "text/plain"

# The order the kinds are offered in.
_KINDS: Final = (MediaKind.DOCUMENT, MediaKind.IMAGE, MediaKind.AUDIO, MediaKind.VIDEO)


def format_label(media_format: str) -> str:
    """The words a person reads for ``media_format``: its label, or the media type itself where it has none."""
    return MEDIA_FORMAT_LABELS.get(media_format, media_format)


def pair_label(from_format: str, to_format: str) -> str:
    """The words a person reads for a conversion's pair of formats: ``PDF to Text``."""
    return f"{format_label(from_format)} to {format_label(to_format)}"


def offered_formats() -> list[MediaFormat]:
    """The types the deployment accepts and plain text, the kinds in one order and each kind's by label."""
    settings = media_ingest_settings()
    accepted = {TEXT_FORMAT}.union(*(settings.allowlist_for(kind) for kind in _KINDS))
    offered = [MediaFormat(format=each, label=format_label(each), kind=kind_from_mime(each)) for each in accepted]
    return sorted(offered, key=lambda each: (_KINDS.index(each.kind), each.label))


__all__ = ["TEXT_FORMAT", "format_label", "offered_formats", "pair_label"]
