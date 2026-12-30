"""Files named by a message: the pending uploads a principal holds, an ask's stored image, and a channel that fetches
each served file of a message by its url as it sends it."""

from __future__ import annotations

import base64
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.channels import ChannelDelivery, ChannelNotification, SendOutcome
from tai42_contract.interactions import (
    MEDIA_ROUTE_PREFIX,
    DisplayBlock,
    FieldElement,
    FormPage,
    MediaItem,
    MediaKind,
    MediaNotFoundError,
)

from tai42_skeleton.app import instance
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.channels import notify
from tai42_skeleton.conversations.media_meta import InboundMediaMeta, InboundMediaMetaStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.interactions import held_media, media_claims, parked_runs, served_media
from tai42_skeleton.interactions.media import store_data_image
from tai42_skeleton.interactions.record_media_claims import claimed_record_media
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.sessions import input_media

from .._fakes.memory_storage import InMemoryBytesStorage
from .._interactions_store import configure_interactions_store
from .conftest import FakeChannel, media_blob, media_meta_on_fakeredis

PICTURE = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 24

FORM_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
"""The schema of a form asking one name."""


def media_id(letter: str) -> str:
    """The media id made of ``letter`` alone."""
    return letter * 43


def image(url: str) -> MediaItem:
    """The image at ``url``."""
    return MediaItem(kind=MediaKind.IMAGE, url=url)


def served(named: str) -> MediaItem:
    """The image ``named`` by its served reference."""
    return image(f"{MEDIA_ROUTE_PREFIX}{named}")


def picture_pages(*sources: str) -> list[FormPage]:
    """The one page of :data:`FORM_SCHEMA`'s form, a picture from each of ``sources`` above its field."""
    pictures = [DisplayBlock(kind="image", src=source) for source in sources]
    return [FormPage(title="Step one", elements=[*pictures, FieldElement(kind="field", name="name")])]


def _page_sources(pages: Sequence[FormPage] | None) -> list[str]:
    return [block.src for page in pages or [] for block in page.display_blocks if block.src is not None]


class FetchingChannel(FakeChannel):
    """A channel that fetches each served file of a message, its form's pictures too, by its url as it sends it."""

    supports_media_notifications = True
    supports_interactive_notifications = True
    supports_form_notifications = True
    supports_form_delivery = True

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[bytes | None] = []
        self.delivered: list[ChannelDelivery] = []

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        items = [*(notification.media or []), *([notification.header] if notification.header else [])]
        await self._fetch([*(item.url for item in items), *_page_sources(notification.pages)])
        return await super().notify(notification)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        await self._fetch([*(item.url for item in delivery.media or []), *_page_sources(delivery.pages)])
        self.delivered.append(delivery)
        return self.outcome(delivery, [f"ask-{len(self.delivered)}"])

    async def _fetch(self, urls: Sequence[str]) -> None:
        for url in urls:
            _, prefix, named = url.rpartition(MEDIA_ROUTE_PREFIX)
            if not prefix:
                continue
            try:
                self.fetched.append((await load_served_media(named, max_bytes=None)).data)
            except MediaNotFoundError:
                self.fetched.append(None)


@dataclass
class Uploads:
    """The media door's uploads: each one's record in ``store``, its bytes in ``blobs``."""

    store: InboundMediaMetaStore
    blobs: InMemoryBytesStorage

    async def upload(self, named: str, principal: str, *, pending_for: float = 600) -> None:
        """A pending picture of ``principal``, ``pending_for`` seconds before its horizon."""
        await self._put(named, principal, PICTURE, "image/png", "pic.png", MediaKind.IMAGE, pending_for)

    async def upload_document(self, named: str, principal: str, data: bytes) -> None:
        """A pending CSV of ``principal`` holding ``data``."""
        await self._put(named, principal, data, "text/csv", "rows.csv", MediaKind.DOCUMENT, 600)

    async def _put(
        self, named: str, principal: str, data: bytes, mime: str, filename: str, kind: MediaKind, pending_for: float
    ) -> None:
        await self.store.put(
            named,
            mime=mime,
            size=len(data),
            sha256="abc",
            filename=filename,
            kind=kind,
            storage_path=media_blob(named),
            pending=True,
            owner_channel_id="",
            owner_participant_identity="",
            bound_record_id=None,
            expiry_at=time.time() + pending_for,
            owner_principal=principal,
        )
        await self.blobs.upload_bytes(media_blob(named), data)

    async def owned_by_a_record(self, named: str, message_id: str) -> None:
        """Make ``named`` the route's record ``message_id``'s own."""
        principal = (await self.meta(named)).owner_principal
        async with claimed_record_media(ROUTE_RECORD_MEDIA_KIND, message_id, [named], principal=principal):
            pass

    async def refused(self, case: str, named: str, principal: str) -> None:
        """Make ``named`` an id no write of ``principal`` takes: ``another's``, ``expired`` or ``unknown``."""
        if case == "another's":
            await self.upload(named, "somebody-else")
        elif case == "expired":
            await self.upload(named, principal, pending_for=-1)
        else:
            assert case == "unknown"

    async def meta(self, named: str) -> InboundMediaMeta:
        """The stored record of ``named``."""
        meta = await self.store.get(named)
        assert meta is not None
        return meta

    async def owner(self, named: str) -> tuple[bool, str | None, str | None]:
        """Whether ``named`` is pending, and the kind and the id of the record that owns it."""
        meta = await self.meta(named)
        return meta.pending, meta.bound_record_kind, meta.bound_record_id

    async def left_as_uploaded(self, named: str, principal: str) -> bool:
        """Whether ``named`` is still ``principal``'s pending upload, claimed by nothing."""
        meta = await self.meta(named)
        return (meta.pending, meta.claims, meta.owner_principal) == (True, (), principal)


@asynccontextmanager
async def uploads_of(monkeypatch: pytest.MonkeyPatch, manager: Any) -> AsyncIterator[Uploads]:
    """The media door over ``manager``'s metadata store, the platform's claiming kinds registered."""
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    blobs = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", blobs)
    for module in (media_claims, held_media, served_media, input_media):
        monkeypatch.setattr(module, "get_conversations_manager", lambda: manager)
    async with media_meta_on_fakeredis(monkeypatch):
        yield Uploads(manager.media_meta, blobs)


def media_door(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A durable conversations manager holding the media door's metadata store alone."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    return SimpleNamespace(durable=True, media_meta=InboundMediaMetaStore(ConversationsSettings()))


def configured_media_store(monkeypatch: pytest.MonkeyPatch, fake_client_ctx: Any) -> None:
    """The interactions store configured, a send's media prepared and read on the fake connection."""
    configure_interactions_store(monkeypatch)
    for module in (served_media, parked_runs, notify):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)


async def stored_ask_image(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> str:
    """The id of the picture an ask attached by value, held by the interactions store on ``fake_redis``."""
    configured_media_store(monkeypatch, fake_client_ctx)
    store = InteractionStore(interactions_settings().key_prefix)
    data_url = f"data:image/png;base64,{base64.b64encode(PICTURE).decode('ascii')}"
    return await store_data_image(store, fake_redis, data_url, ttl_seconds=120)


__all__ = [
    "FORM_SCHEMA",
    "PICTURE",
    "FetchingChannel",
    "Uploads",
    "configured_media_store",
    "image",
    "media_door",
    "media_id",
    "picture_pages",
    "served",
    "stored_ask_image",
    "uploads_of",
]
