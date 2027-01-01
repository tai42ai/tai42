"""The marks a thread's owner sets in the finished-thread ledger of the store that holds the thread."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from tai42_kit.llm.checkpoint.retention import ThreadRetention, platform_retention

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tai42_kit.llm.checkpoint.ledger import FinishedThreadLedger


async def _ledger(provider: str | None, conn_string: str | None) -> FinishedThreadLedger:
    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry, configured_store

    return await checkpoint_registry().ledger(*configured_store(provider, conn_string))


async def mark_threads_finished(
    thread_ids: Sequence[str],
    *,
    retention: ThreadRetention | None = None,
    provider: str | None = None,
    conn_string: str | None = None,
) -> None:
    """Mark ``thread_ids`` finished now, in the ledger of the store that holds them.

    They become deletable their finished retention after now: ``retention``'s (the owner's
    declaration, see :func:`~tai42_kit.llm.checkpoint.retention.resolve_retention`), else the
    platform's. ``provider`` and ``conn_string`` name the store as
    :func:`~tai42_kit.llm.checkpoint.checkpoint_registry.configured_store` resolves them: ``None`` is the
    deployment's own store. A caller that checkpoints on a per-run provider passes it.
    An empty sequence is a no-op; a store error propagates.
    """
    if not thread_ids:
        return
    finished_minutes = (retention or platform_retention()).finished_minutes
    ledger = await _ledger(provider, conn_string)
    await ledger.mark(list(thread_ids), datetime.now(UTC) + timedelta(minutes=finished_minutes))


async def mark_threads_active(
    thread_ids: Sequence[str],
    *,
    retention: ThreadRetention | None = None,
    provider: str | None = None,
    conn_string: str | None = None,
) -> None:
    """Take ``thread_ids`` out of the ledger before a run starts on them, recording ``retention``'s waiting.

    ``retention`` is the owner's declaration for the threads (``None``: the platform's); the store
    records its waiting where the waiting horizon is swept. ``provider`` and ``conn_string`` resolve
    as in :func:`mark_threads_finished`.
    """
    if not thread_ids:
        return
    ledger = await _ledger(provider, conn_string)
    await ledger.start(list(thread_ids), retention)
