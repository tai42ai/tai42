"""A turn's attachments as the media ids of the files the platform serves; a file it does not serve refuses."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.interactions.served_reference import deployment_media_id

if TYPE_CHECKING:
    from tai42_contract.interactions import MediaItem


class UnservedAttachmentError(ValueError):
    """An attachment of the turn is no medium the platform serves."""


def served_attachment_ids(attachments: list[MediaItem] | None) -> list[str]:
    """The media ids of ``attachments``; one the platform does not serve raises :class:`UnservedAttachmentError`."""
    media_ids: list[str] = []
    for item in attachments or []:
        media_id = deployment_media_id(item.url)
        if media_id is None:
            raise UnservedAttachmentError(f"attachment {item.url!r} is no medium the platform serves")
        media_ids.append(media_id)
    return media_ids


__all__ = ["UnservedAttachmentError", "served_attachment_ids"]
