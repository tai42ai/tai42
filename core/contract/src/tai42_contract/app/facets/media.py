"""The served-media facet (``app.media``): ingest, bind, read and let go of stored media."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from tai42_contract.conversations import InboundMediaKind
from tai42_contract.interactions.models.media import IngestedMedia, MediaOrigin, PrincipalMediaOrigin, StoredMedia
from tai42_contract.sessions import SessionOriginKind


@runtime_checkable
class AppMedia(Protocol):
    """The served-media seam (ingest, bind, read, let go) — the ``app.media`` namespace.

    A channel adapter or the web upload door streams inbound bytes through the ONE
    ``ingest_media`` chokepoint; the platform caps, sniffs, stores, and mints a served
    reference, returning the typed :class:`IngestedMedia`. ``read_media`` reads a stored media
    back by its id under the served route's rules. The body is the skeleton's; this facet is the
    contract the doors and the impl agree on.
    """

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
        """Ingest one streamed inbound media, returning its served reference and metadata.

        Reads ``source`` under the platform's per-kind byte cap (raising loudly on a cap crossing,
        never truncating), sniffs the real type, agrees it against ``declared_mime``, stores the
        bytes by reference, and returns an :class:`IngestedMedia` whose ``item`` carries the served
        ``{MEDIA_ROUTE_PREFIX}{media_id}`` url. Raises a
        :class:`~tai42_contract.interactions.MediaError` subclass on an over-cap /
        disallowed-type / unfetchable / store-unavailable outcome — never a silent skip.

        ``own`` holds the caps and accepted types the connection or chat the media came in on sets for
        itself; each one it leaves unset, and all of them where ``own`` is ``None``, are the platform's.

        Two-phase (upload-then-attach) support rides ``origin.message_id``: when it is ``None`` the
        item is ingested PENDING (retained only for ``MEDIA_INGEST_PENDING_TTL_SECONDS``, owned by
        ``(origin.channel_id, origin.participant_identity)``) so a door that receives the bytes
        before the owning message exists (the web upload door) can bind it later with
        :meth:`bind_media`; when it is set the item is bound at ingest and kept for the
        installation's answer retention (the vendor channels, which know the message id at fetch
        time).
        ``IngestedMedia.pending`` reports which state resulted.
        """
        ...

    async def bind_media(self, media_id: str, *, origin: MediaOrigin | PrincipalMediaOrigin) -> IngestedMedia:
        """Bind a ``media_id`` to the record ``origin`` names.

        Called when a record finally references a ``media_id`` ingested pending. ``origin`` names the
        item's owner and the record: a :class:`MediaOrigin` a channel's visitor and its message
        (``origin.message_id`` is REQUIRED here), a :class:`PrincipalMediaOrigin` the principal that
        uploaded the item and the record by its id. A PENDING item of that owner is bound and
        kept for the installation's answer retention; a re-bind to the SAME record is idempotent. An
        item another record already holds stays that record's, its life unchanged, and the record
        named holds its id.
        Raises loudly, never silently:
        :class:`~tai42_contract.interactions.MediaNotFoundError` — one uniform error for an unknown,
        an expired-pending, or a pending ``media_id`` NOT owned by the owner ``origin`` names, whether
        ``(origin.channel_id, origin.participant_identity)`` or ``origin.principal`` (no ownership
        oracle — the three cases are indistinguishable to the caller). Returns the bound
        :class:`IngestedMedia` (``pending == False``).
        """
        ...

    async def read_media(self, media_id: str, *, max_bytes: int) -> StoredMedia:
        """Read the stored media the served route ``{MEDIA_ROUTE_PREFIX}{media_id}`` serves.

        The same rules as that route apply. ``max_bytes`` is the caller's bound on the size it
        accepts; a larger media is refused, never truncated, and an inbound item is refused from its
        recorded size before its bytes are loaded. Returns the bytes and their stored MIME type.
        Raises loudly, never silently:
        :class:`~tai42_contract.interactions.MediaNotFoundError` — one uniform error for a malformed
        id, an unknown id (never stored, or its media removed), an item still pending (not yet bound
        to its message), an inbound record whose bytes are absent, and a deployment with no media
        store configured (no oracle; the route answers a malformed id with its own error and the rest
        alike);
        :class:`~tai42_contract.interactions.MediaStoreUnavailableError` — the record exists and no
        blob provider is registered;
        :class:`~tai42_contract.interactions.MediaTooLargeError` — the stored media is larger than
        ``max_bytes``.
        A fault of the store itself propagates unchanged.
        """
        ...

    def record_media_let_go(
        self, record_kind: SessionOriginKind, record_name: str, held: Sequence[str], named: Sequence[str]
    ) -> AbstractAsyncContextManager[None]:
        """Let go of the media of ``held`` that ``named`` no longer holds, while the block writes or deletes the record.

        ``held`` is what the stored input of the record held before the write, ``named`` what the written one
        names, empty for a delete. The platform removes a media the record let go once the block returned; where
        the block raises, the record keeps each media it still names. Media another record owns are left.
        """
        ...


__all__ = ["AppMedia"]
