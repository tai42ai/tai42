"""A publication's version bodies: how one is made, stored and read back."""

from __future__ import annotations

import secrets
import string
from typing import Any, Final

from tai42_contract.publications import PublicationSource, PublicationVersionBody, PublishedFiles
from tai42_contract.sandbox.models import PreparedEnvironment

#: The kind of publication that runs in a sandbox of its owner's.
APP_KIND: Final = "app"

_PREVIEW_CHARACTERS: Final = string.ascii_lowercase + string.digits
_PREVIEW_LENGTH: Final = 8


def empty_body(kind: str) -> PublicationVersionBody:
    """The body of a new publication's version with no content, its ``store`` minted."""
    return PublicationVersionBody(kind=kind, store=secrets.token_hex(16))


def content_body(
    held: PublicationVersionBody,
    *,
    files: PublishedFiles,
    source: PublicationSource,
    environment: PreparedEnvironment | None = None,
    start: str | None = None,
    port: int | None = None,
) -> PublicationVersionBody:
    """The body of a version with content, its ``preview`` minted; its ``kind`` and ``store`` are those of ``held``."""
    return PublicationVersionBody(
        kind=held.kind,
        store=held.store,
        preview="".join(secrets.choice(_PREVIEW_CHARACTERS) for _ in range(_PREVIEW_LENGTH)),
        files=files,
        source=source,
        environment=environment,
        start=start,
        port=port,
    )


def stored_body(body: PublicationVersionBody) -> dict[str, Any]:
    """The JSON a version stores: the fields the body holds, none it is without."""
    return body.model_dump(mode="json", exclude_none=True)


def read_body(raw: dict[str, Any]) -> PublicationVersionBody:
    """A stored version's body; one that does not parse raises."""
    return PublicationVersionBody.model_validate(raw)


__all__ = ["APP_KIND", "content_body", "empty_body", "read_body", "stored_body"]
