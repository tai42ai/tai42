"""The publication: content or a page of the platform's served at an address of its own."""

from __future__ import annotations

from tai42_contract.publications.models import (
    PUBLICATION_KIND,
    PublicationOwnership,
    PublicationSettings,
    PublicationSource,
    PublicationVersionBody,
    PublishedFiles,
    SessionSource,
    StoredSource,
    UploadSource,
)
from tai42_contract.publications.page_kind import PublishedPageKind

__all__ = [
    "PUBLICATION_KIND",
    "PublicationOwnership",
    "PublicationSettings",
    "PublicationSource",
    "PublicationVersionBody",
    "PublishedFiles",
    "PublishedPageKind",
    "SessionSource",
    "StoredSource",
    "UploadSource",
]
