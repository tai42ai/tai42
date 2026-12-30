"""The internal notifications sink — the one pipeline every writer of the in-app feed lands through.

Storage is Redis, reusing the interactions connection (``interactions_settings().redis``, the
``INTERACTIONS_REDIS_*`` env), every key scoped by the interactions ``key_prefix`` (default
``interactions:``) exactly as :class:`InteractionStore` scopes its own, so two deployments
sharing one interactions Redis under distinct ``INTERACTIONS_KEY_PREFIX`` values keep separate
feeds. A notification is one JSON record — ``id``, ``message``, ``recipient`` (a channel
delivery address), ``audience`` (the principal it is addressed to), ``owner`` (the acting
principal of its write), ``key`` (the key the write acted as), ``about`` (the thing it names:
``{"kind", "name"}`` for a record of a registered kind, ``{"run"}`` for a run), the optional
richer-send forms ``media`` / ``template`` / ``options`` / ``location`` / ``sections`` /
``header`` / ``footer`` / ``schema`` / ``data`` / ``pages`` / ``wording``, and a server-side
``created_at``. The rich fields are stored and returned as given; rendering them is the host
inbox's own surface. ``media`` is stored raw, never substituted to a served reference — the
deployment-wide feed carries no TTL to bound a served key's lifetime.

A record lands, in one pipeline, on the per-identity feed
``{key_prefix}notifications:identity:{id}`` of each of its readers — its ``owner``, its
addressee, the owner of the thing it names, the key that wrote it and the key a named run ran
as — one push per distinct identity, and on the deployment-wide feed
``{key_prefix}notifications:feed`` where it is addressed to nobody or to a service principal,
whose feed nothing reads. The writer hands the address resolved where the principal's row
stood (:class:`~tai42_skeleton.access_control.write_audience.Addressee`) and names no feed; the
sink looks no principal up. A reader reads its own feed and, for an administrator, the
deployment-wide one; post-filtering a shared bounded feed is never done — it would silently
truncate a reader's own record out of the window before the filter ran.

Every feed is a bounded newest-first ring: each push trims it (LTRIM) to
``channels_settings().notifications_feed_max`` entries, a documented retention bound, not a
silent truncation of an error. A per-identity feed carries a rolling TTL
(``channels_settings().notifications_feed_ttl_seconds``) refreshed on every push, so a key
minted one-per-distinct-identity cannot accumulate forever; the deployment-wide feed carries
none, so a quiet period never drops it. A per-identity feed is deleted whole where its id is given
to another account.

Loud by contract: a Redis failure or a malformed stored record propagates — no swallowed error,
no silent fallback.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from redis.asyncio import Redis
from tai42_contract.access_control.models import reads_its_own_feed
from tai42_contract.channels import ChannelTemplate, Option, OptionSection
from tai42_contract.interactions.models import FormData, FormPage, LocationElement, MediaItem, Wording
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.channels.settings import channels_settings
from tai42_skeleton.interactions.settings import (
    INTERACTIONS_NOT_CONFIGURED_CODE,
    INTERACTIONS_NOT_CONFIGURED_MESSAGE,
    interactions_settings,
    interactions_store_configured,
)

# The deployment-wide feed: ``{key_prefix}notifications:feed``.
_DEPLOYMENT_FEED_SUFFIX = "notifications:feed"
# A reader's own feed: ``{key_prefix}notifications:identity:{id}``.
_IDENTITY_FEED_SUFFIX = "notifications:identity:"


def notification_id(*parts: str) -> str:
    """A writer-given notification id: ``uuid5(NAMESPACE_URL, …)`` over ``parts`` joined by a newline.

    No part may hold a newline, so two writers' part lists never fold under one id, and a second
    write of one notification is the same id to the read.
    """
    for part in parts:
        if "\n" in part:
            raise ValueError(f"notification id part {part!r} holds a newline")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "\n".join(parts)))


@dataclass(frozen=True, slots=True)
class NotificationSubject:
    """The thing a notice is about, with its readers for it: the thing's owner at the write and a run's key."""

    about: dict[str, str]
    owner: str | None = None
    key: str | None = None

    @classmethod
    def record(cls, kind: str, name: str, *, owner: str | None) -> NotificationSubject:
        """A record of the registered kind ``kind`` named ``name``, owned by ``owner`` at the write."""
        return cls(about={"kind": kind, "name": name}, owner=owner)

    @classmethod
    def run(cls, run_id: str, *, principal: str | None, key: str | None) -> NotificationSubject:
        """The run of the runs index's row ``run_id``, run as ``principal`` and, key-bound, ``key``."""
        return cls(about={"run": run_id}, owner=principal, key=key)


class NotificationSink:
    """Redis-backed store for internal notifications: land one record on its readers' feeds, read a reader's.

    Operations take the redis client as an argument (mirroring ``InteractionStore``); each caller
    opens it via ``client_ctx(RedisClient, interactions_settings().redis)``. ``max_feed_length`` is
    every feed's ring bound; ``identity_feed_ttl_seconds`` the rolling TTL of a per-identity feed.
    """

    def __init__(self, key_prefix: str, max_feed_length: int, identity_feed_ttl_seconds: int) -> None:
        """Build a sink over ``key_prefix`` with the ring bound and the per-identity feed TTL."""
        self._prefix = key_prefix
        self._deployment_feed_key = f"{key_prefix}{_DEPLOYMENT_FEED_SUFFIX}"
        self._max_feed_length = max_feed_length
        self._identity_feed_ttl_seconds = identity_feed_ttl_seconds

    def _identity_feed_key(self, identity: str) -> str:
        return f"{self._prefix}{_IDENTITY_FEED_SUFFIX}{identity}"

    def _landing_feeds(
        self, address: Addressee | None, owner: str | None, key: str | None, subject: NotificationSubject | None
    ) -> tuple[list[str], bool]:
        """The per-identity feed keys a record lands on, each once, and whether it lands deployment-wide."""
        deployment_wide = address is None or not reads_its_own_feed(address.kind)
        readers = [owner, None if deployment_wide or address is None else address.principal, key]
        if subject is not None:
            readers += [subject.owner, subject.key]
        identities = dict.fromkeys(reader for reader in readers if reader is not None)
        return [self._identity_feed_key(identity) for identity in identities], deployment_wide

    def _queue_push_bounded(self, pipe: Any, feed_key: str, payload: str, ttl_seconds: int | None = None) -> None:
        pipe.lpush(feed_key, payload)
        pipe.ltrim(feed_key, 0, self._max_feed_length - 1)
        if ttl_seconds is not None:
            pipe.expire(feed_key, ttl_seconds)

    async def record(
        self,
        r: Redis,
        message: str,
        recipient: str | None,
        *,
        address: Addressee | None = None,
        owner: str | None = None,
        key: str | None = None,
        subject: NotificationSubject | None = None,
        notification_id: str | None = None,
        media: list[dict] | None = None,
        template: dict | None = None,
        options: list[dict] | None = None,
        location: dict | None = None,
        sections: list[dict] | None = None,
        header: dict | None = None,
        footer: str | None = None,
        schema: dict[str, Any] | None = None,
        data: dict | None = None,
        pages: list[dict] | None = None,
        wording: dict | None = None,
    ) -> dict:
        """Land one notification on every feed its readers read, in one pipeline, and return the stored record.

        ``id`` is a fresh uuid unless the writer gives ``notification_id``; ``created_at`` is
        minted here. ``address`` is the principal addressed (``None``: nobody), ``owner`` and
        ``key`` the acting principal and key of the write (``None`` on the platform's own), and
        ``subject`` the thing the notice names. The rich forms arrive JSON-serialized and are
        stored as given. One pipeline executed once, so a failure never lands the record on
        some of its feeds and not the others.
        """
        record = {
            "id": notification_id if notification_id is not None else str(uuid.uuid4()),
            "message": message,
            "recipient": recipient,
            "audience": address.principal if address is not None else None,
            "owner": owner,
            "key": key,
            "about": subject.about if subject is not None else None,
            "media": media,
            "template": template,
            "options": options,
            "location": location,
            "sections": sections,
            "header": header,
            "footer": footer,
            "schema": schema,
            "data": data,
            "pages": pages,
            "wording": wording,
            "created_at": datetime.now(UTC).isoformat(),
        }
        payload = json.dumps(record)
        identity_feeds, deployment_wide = self._landing_feeds(address, owner, key, subject)
        pipe = r.pipeline()
        for feed_key in identity_feeds:
            self._queue_push_bounded(pipe, feed_key, payload, self._identity_feed_ttl_seconds)
        if deployment_wide:
            self._queue_push_bounded(pipe, self._deployment_feed_key, payload)
        await pipe.execute()
        return record

    async def read(self, r: Redis, identity: str, *, deployment_wide: bool) -> list[dict]:
        """``identity``'s feed and, with ``deployment_wide``, the deployment-wide one: newest-first, each ``id`` once.

        A malformed stored record raises out of ``json.loads`` rather than being skipped.
        """
        feed_keys = [self._identity_feed_key(identity)]
        if deployment_wide:
            feed_keys.append(self._deployment_feed_key)
        pipe = r.pipeline()
        for feed_key in feed_keys:
            pipe.lrange(feed_key, 0, -1)
        feeds = cast("list[list[str]]", await pipe.execute())
        by_id: dict[str, dict] = {}
        for raw_items in feeds:
            for item in raw_items:
                stored = json.loads(item)
                by_id.setdefault(stored["id"], stored)
        return sorted(by_id.values(), key=lambda stored: stored["created_at"], reverse=True)

    async def remove_identity_feed(self, r: Redis, identity: str) -> None:
        """Delete ``identity``'s feed; one that is not there is nothing to delete."""
        await r.delete(self._identity_feed_key(identity))


def _notification_sink() -> NotificationSink:
    """The sink over the interactions key prefix, bounded by the channels feed settings read now."""
    bounds = channels_settings()
    return NotificationSink(
        interactions_settings().key_prefix, bounds.notifications_feed_max, bounds.notifications_feed_ttl_seconds
    )


async def record_notification(
    message: str,
    recipient: str | None = None,
    *,
    address: Addressee | None = None,
    owner: str | None = None,
    key: str | None = None,
    subject: NotificationSubject | None = None,
    notification_id: str | None = None,
    media: list[MediaItem] | None = None,
    template: ChannelTemplate | None = None,
    options: list[Option] | None = None,
    location: LocationElement | None = None,
    sections: list[OptionSection] | None = None,
    header: MediaItem | None = None,
    footer: str | None = None,
    schema: dict[str, Any] | None = None,
    data: FormData | None = None,
    pages: list[FormPage] | None = None,
    wording: Wording | None = None,
) -> dict:
    """Write one notification through the sink's one pipeline and return the stored record.

    The sole writer of the feed: opens the interactions Redis connection and delegates to
    :meth:`NotificationSink.record`. The rich forms (already contract-validated by the caller)
    are JSON-serialized here. Every Redis or serialization failure propagates loudly.
    """
    # The in-app feed is interactions-Redis-backed, so every feed write refuses with
    # the feature's named 501 when the store is unconfigured — this is the sole writer
    # of the feed, so no path reaches an absent store and opaquely 500s. The
    # NotSupportedError import is function-local: the operations package pulls in the app
    # surface, which imports back through this channels module, so a module-level import
    # would cycle.
    from tai42_skeleton.operations import NotSupportedError

    if not interactions_store_configured():
        raise NotSupportedError(INTERACTIONS_NOT_CONFIGURED_MESSAGE, extra={"code": INTERACTIONS_NOT_CONFIGURED_CODE})
    sink = _notification_sink()
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await sink.record(
            r,
            message,
            recipient,
            address=address,
            owner=owner,
            key=key,
            subject=subject,
            notification_id=notification_id,
            media=[item.model_dump(mode="json") for item in media] if media is not None else None,
            template=template.model_dump(mode="json") if template is not None else None,
            options=[option.model_dump(mode="json") for option in options] if options is not None else None,
            location=location.model_dump(mode="json") if location is not None else None,
            sections=[section.model_dump(mode="json") for section in sections] if sections is not None else None,
            header=header.model_dump(mode="json") if header is not None else None,
            footer=footer,
            schema=schema,
            data=data.model_dump(mode="json") if data is not None else None,
            pages=[page.model_dump(mode="json") for page in pages] if pages is not None else None,
            wording=wording.model_dump(mode="json") if wording is not None else None,
        )


async def read_notifications(identity: str, *, deployment_wide: bool) -> list[dict]:
    """``identity``'s feed and, with ``deployment_wide``, the deployment-wide one, newest-first, each ``id`` once.

    Every Redis or serialization failure propagates loudly.
    """
    sink = _notification_sink()
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await sink.read(r, identity, deployment_wide=deployment_wide)


async def remove_identity_feed(identity: str) -> None:
    """Delete ``identity``'s feed; without an interactions store there is no feed.

    Every Redis failure propagates loudly.
    """
    if not interactions_store_configured():
        return
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        await _notification_sink().remove_identity_feed(r, identity)
