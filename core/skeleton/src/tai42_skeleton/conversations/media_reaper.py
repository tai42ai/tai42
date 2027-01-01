"""The inbound-media retention reaper — the SOLE deleter of an ingested blob + its metadata.

A run-until-cancelled loop that walks the durable ``media-meta:expiry`` index for every ``media_id``
past its horizon — a PENDING upload no record owns, past its last claim's or its upload's
``pending_ttl_seconds``, removed only where no claiming record names it; a BOUND media past the
installation's answer retention; a media its record let go, removed only where that record no longer
names it — and, per member, deletes the blob, then the metadata hash with its expiry member, in THAT order, so a crash
mid-delete is re-driven on the next pass and never leaves an orphan. The results of a file's conversions end with
it: let go before its delete and made due after it, while a file whose delete fails still names them and keeps them.
The blob path is a pure function of the ``media_id`` (``inbound_media_blob_path``), so the reaper derives it from the
durable index member alone: a member whose hash is already gone is still reclaimed. Nothing else deletes a blob /
meta hash / expiry member: the hash carries no Redis TTL, so this loop closes the orphaned-blob gap that an object
store's lack of TTL would otherwise leave.

A per-member delete fault that is NOT a missing blob is logged loudly AND evented, and the member is
LEFT in the index for the next pass — a DEFINED retry, never a swallow. The blob is deleted through
the resource manager's held-object gate, so a blob a stored object names is kept with its record: its
refusal, naming the holders, is logged and evented each pass until the holder is removed. A whole-scan
fault (the index read itself) propagates. The loop is a no-op each pass when the conversations store is unconfigured or
no blob provider is registered.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING

from tai42_contract.states import StateContext

from tai42_skeleton.app.lifecycle.lifespan import SYSTEM_DOOR
from tai42_skeleton.authz.execution import bind_internal_identity
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import (
    CONVERSION_MEDIA_KIND,
    InboundMediaMetaStore,
    inbound_media_blob_path,
)
from tai42_skeleton.hooks.platform_events import emit_platform_event
from tai42_skeleton.interactions.media_claims import (
    kept_by_its_record,
    let_go_owned_media,
    release_owned_media,
    settle_written_claims,
)
from tai42_skeleton.settings.media_ingest import media_retention_settings
from tai42_skeleton.states.context import state_context

if TYPE_CHECKING:
    from tai42_skeleton.template import ResourceManager

logger = logging.getLogger(__name__)

# The platform-event topic emitted when a due member's blob delete fails with anything other than a
# missing blob: the member is kept for the next pass. Core states the fact; a deployment wires a hook
# on this topic to decide what an operator sees. Best-effort, like the interactions reaper's events;
# the payload names the ``media_id`` only, never the blob or a credential.
MEDIA_REAP_FAILED_EVENT_TOPIC = "conversations_media_reap_failed"


async def _reap_one_media(
    manager: ResourceManager, store: InboundMediaMetaStore, media_id: str, *, result_ids: Sequence[str]
) -> None:
    """Delete one due member's blob (if present) then its metadata hash + expiry member, idempotently.

    The conversion results the member owns, ``result_ids``, are let go before the delete; those its record names
    when it goes are made due after it.

    A missing blob (``FileNotFoundError``) is the contract's own idempotent-caller instruction: it means
    the blob is already absent (a re-driven crash, or a record whose upload never landed), so the record
    is still dropped. Any OTHER exception from the blob delete (a held blob's
    :class:`~tai42_skeleton.template.errors.StoredObjectHeldError` among them)
    propagates to the per-member guard, which keeps the member for the next pass — the blob delete
    precedes the record delete, so the member is never removed while its blob may still exist. The blob is
    no stored file and the pass no request's write, so the delete is made under no owner's standing.
    """
    for result_id in result_ids:
        await let_go_owned_media(result_id, kind=CONVERSION_MEDIA_KIND, record_id=media_id)
    storage_path = inbound_media_blob_path(media_id)
    try:
        await manager.delete_object(storage_path, standing=nullcontext())
    except FileNotFoundError:
        logger.warning("media retention reaper: blob %s already absent; dropping its metadata record", storage_path)
    for result_id in await store.delete(media_id):
        await release_owned_media(result_id, kind=CONVERSION_MEDIA_KIND, record_id=media_id)


async def _reap_due_media_member(manager: ResourceManager, store: InboundMediaMetaStore, media_id: str) -> bool:
    """Reap one due member, a pending or a let-go one only where no record of its own names it; whether it was reaped.

    A pending media's claiming records are asked first and the media settled to the first that names it; where none
    does it is removed only if its horizon is still the one read before they were asked. A let-go media's owning
    record is asked, and one it still names is kept.
    """
    score = await store.score(media_id)
    if score is None:
        return False
    meta = await store.get(media_id)
    if meta is not None and meta.pending and not meta.retiring:
        if await settle_written_claims(meta):
            return False
        if not await store.retire(media_id, read_score=score):
            return False
    elif meta is not None and await kept_by_its_record(meta, read_score=score):
        return False
    await _reap_one_media(manager, store, media_id, result_ids=() if meta is None else meta.result_ids)
    return True


async def reap_expired_media_once() -> int:
    """Run one reaper pass, deleting up to the due-scan limit of media past its horizon; return how many were reaped.

    A no-op (returns 0) when the conversations store is unconfigured (no durable index to walk) or no
    blob provider is registered (nothing to delete through). The index read is outside the per-member
    guard, so a scan-level fault propagates; a per-member delete fault is logged + evented and its member
    kept for the next pass.

    The pass runs under the ``system`` door — a job the platform starts for itself — as the
    platform-internal principal, with no subject and no actor, so every write it reaches (the blob
    delete's held check) carries that door and every check it meets admits it.
    """
    async with bind_internal_identity():
        with state_context(StateContext(door=SYSTEM_DOOR.name, candidates=None, thread=None, actor=None)):
            return await _reap_due_media()


async def _reap_due_media() -> int:
    manager = get_conversations_manager()
    if not manager.durable:
        return 0
    from tai42_skeleton.app import instance

    storage = instance.app.storage
    if storage.provider is None:
        return 0
    resource_manager = storage.resource_manager
    store = manager.media_meta
    reaped = 0
    now = time.time()
    for media_id in await store.due_expiry_ids(now):
        # Guard each member: one member whose blob delete deterministically faults must not abort the
        # whole pass and strand the others. Log loudly, event it, keep it for the next pass, continue.
        try:
            if await _reap_due_media_member(resource_manager, store, media_id):
                reaped += 1
        except Exception:
            logger.error(
                "media retention reaper failed deleting media %s; leaving it in the index for the next pass",
                media_id,
                exc_info=True,
            )
            await emit_platform_event(
                MEDIA_REAP_FAILED_EVENT_TOPIC, {"media_id": media_id}, failure_desc=f"for media {media_id}"
            )
    return reaped


async def run_media_reaper_loop() -> None:
    """Run the media retention reaper until cancelled.

    Each pass sleeps the configured interval, then reaps every media past its horizon. A per-pass error
    is logged loudly and the loop survives to the next interval — a silently dead reaper would orphan
    every abandoned pending upload and every expired bound blob, the exact failures this loop removes —
    while a cancellation (shutdown) propagates for a clean exit.
    """
    while True:
        await asyncio.sleep(media_retention_settings().reaper_interval_seconds)
        try:
            reaped = await reap_expired_media_once()
            if reaped:
                logger.info("media retention reaper reaped %d media item(s)", reaped)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("media retention reaper pass failed; retrying next interval", exc_info=True)
