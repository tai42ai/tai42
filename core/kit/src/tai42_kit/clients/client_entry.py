"""One pooled client's record: its leases, its idle time and whether its close has been claimed."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_kit.clients.base import PooledClient


class ClientEntry:
    """A pooled client plus its live-lease bookkeeping.

    ``leases`` counts the ``current()`` bodies holding this client right now. A
    client belonging to a retired epoch, or evicted while held or while still being
    created, closes on its last lease release. Whoever takes an entry out of its map
    to close it marks it ``closing`` while the client epoch is held, so no path closes it
    twice. ``build_options`` are the non-identity build kwargs the client was created
    with; a later request for the same identity carrying different build options is a
    configuration conflict. ``creator`` is the :class:`PooledClient` instance that created
    the client; a drain and the loop's shutdown, which have no caller's instance, close it
    through that one. ``idle_seconds`` is how long the client stays pooled without a lease
    (``None``: as long as its epoch), and ``idle_end`` the timer that then closes it.
    ``lease_failed`` is whether a lease ended in an error: such a lease may have left a
    request of its own running on the client.
    """

    __slots__ = (
        "build_options",
        "client",
        "closing",
        "creator",
        "idle_end",
        "idle_seconds",
        "lease_failed",
        "leases",
    )

    def __init__(self, client: object, creator: PooledClient, build_options: dict, idle_seconds: float | None) -> None:
        """Record ``client``, created by ``creator``, with no lease yet."""
        self.client = client
        self.creator = creator
        self.leases = 0
        self.lease_failed = False
        self.closing = False
        self.build_options = build_options
        self.idle_seconds = idle_seconds
        self.idle_end: asyncio.TimerHandle | None = None

    def lease(self) -> None:
        """Count one more lease; the client is no longer idle."""
        self.leases += 1
        self._stop_idle()

    def mark_closing(self) -> None:
        """Claim the client's close for the caller, who holds the client epoch."""
        self.closing = True
        self._stop_idle()

    def _stop_idle(self) -> None:
        if self.idle_end is not None:
            self.idle_end.cancel()
            self.idle_end = None
