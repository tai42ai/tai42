"""The one keep of a waiting run's checkpoint thread: it lengthens the thread's stored life, whoever wrote it last."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_kit.llm.checkpoint.ledger import as_utc
from tai42_kit.llm.checkpoint.providers import checkpoint_provider

if TYPE_CHECKING:
    from datetime import datetime


async def keep_checkpoint_thread(
    thread_id: str,
    *,
    until: datetime,
    provider: str | None = None,
    conn_string: str | None = None,
) -> None:
    """Keep every key ``thread_id`` holds, in every namespace, at least until ``until``.

    No life is shortened and no key is created: a thread the store does not hold is left alone.
    ``until`` must be timezone-aware. ``provider`` and ``conn_string`` name the store as
    :func:`~tai42_kit.llm.checkpoint.checkpoint_registry.configured_store` resolves them: ``None`` is the
    deployment's own store. A store error propagates.

    Only a store whose keys expire by themselves (``native_ttl``) has anything to lengthen; on any other
    this does nothing. A swept store's threads leave it only through the checkpoint sweep, which spares a
    thread a live-thread filter claims whatever its age, and an in-process store's threads end with the
    process.
    """
    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry, configured_store

    kept_until = as_utc(until)
    resolved_provider, resolved_conn = configured_store(provider, conn_string)
    registration = checkpoint_provider(resolved_provider)
    if registration.facts.retention != "native_ttl":
        return
    resource = await checkpoint_registry().resource(resolved_provider, resolved_conn)
    await registration.keep_thread(resource, thread_id, kept_until)
