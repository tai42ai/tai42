"""The ``app.media`` namespace, forwarding to the served-media seam (ingest, bind, read, let go).

``ingest_media`` streams one inbound media through the platform's cap/sniff/allowlist/store
chokepoint in :mod:`tai42_skeleton.interactions.media_ingest` and returns its served reference;
``bind_media`` binds a pending two-phase upload to its record; ``read_media`` reads a
stored media back by its id through :mod:`tai42_skeleton.interactions.served_media`, the reader
the served route uses; ``record_media_let_go`` lets go of what a record no longer names through
:mod:`tai42_skeleton.operations.record_target`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from contextlib import AbstractAsyncContextManager

    from pydantic import BaseModel
    from tai42_contract.conversations import InboundMediaKind
    from tai42_contract.interactions.models import IngestedMedia, MediaOrigin, PrincipalMediaOrigin, StoredMedia
    from tai42_contract.sessions import SessionOriginKind

    from tai42_skeleton.app.server import TaiMCP


class MediaFacet:
    """``app.media`` — the served-media seam's entry surface (``AppMedia``): ingest, bind, read, let go."""

    __slots__ = ("_app",)

    def __init__(self, app: TaiMCP) -> None:
        """Bind the owning ``app``."""
        self._app = app

    async def ingest_media(
        self,
        *,
        source: AsyncIterator[bytes],
        kind_hint: InboundMediaKind | str | None,
        declared_mime: str | None,
        filename: str | None,
        declared_size: int | None,
        origin: MediaOrigin,
        own: BaseModel | None = None,
    ) -> IngestedMedia:
        """Ingest one streamed inbound media, returning its served reference and metadata."""
        return await self._app._media_ingest_media(
            source=source,
            kind_hint=kind_hint,
            declared_mime=declared_mime,
            filename=filename,
            declared_size=declared_size,
            origin=origin,
            own=own,
        )

    async def bind_media(self, media_id: str, *, origin: MediaOrigin | PrincipalMediaOrigin) -> IngestedMedia:
        """Bind a PENDING media of the owner ``origin`` names, kept for the installation's answer retention."""
        return await self._app._media_bind_media(media_id, origin=origin)

    async def read_media(self, media_id: str, *, max_bytes: int) -> StoredMedia:
        """Read the stored media the served route serves for ``media_id``, within ``max_bytes``."""
        return await self._app._media_read_media(media_id, max_bytes=max_bytes)

    def record_media_let_go(
        self, record_kind: SessionOriginKind, record_name: str, held: Sequence[str], named: Sequence[str]
    ) -> AbstractAsyncContextManager[None]:
        """Let go of the media of ``held`` that ``named`` no longer holds, while the block writes the record."""
        from tai42_skeleton.operations.record_target import record_media_let_go

        return record_media_let_go(record_kind, record_name, held, named)
