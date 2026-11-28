"""The runtime sessions this worker holds, by the ledger id of the row each serves.

A held kit session is the handle of a runtime session this worker created; it is no owner fact
of its row, and the create reads no map of who holds a key. The map keeps each held session
alive until the session ends on this worker — its sleep, its destroy, its reap, the walk's act on
its row, or a read that finds its row no longer the running row it was created as — which kills
every exec it started and drops it. The map is read by row: a handle whose row is no longer the
running row it was created as is ended at that read, so no verb acts on a compute through a handle
another create displaced.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from tai42_kit.sandbox.kit_session import KitSandboxSession

if TYPE_CHECKING:
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.session import ManagedSandboxSession


class HeldSessions:
    """This worker's map of the runtime sessions it holds, by ledger id."""

    def __init__(self) -> None:
        """Start holding none."""
        self._held: dict[str, KitSandboxSession] = {}

    def add(self, session: KitSandboxSession) -> None:
        """Hold ``session``'s runtime session."""
        self._held[session.id] = session

    async def serving(self, row: SessionRow) -> KitSandboxSession | None:
        """The handle this worker holds while ``row`` is still the running row it was created as, or ``None``.

        A held handle ``row`` no longer serves — no longer ``running``, or brought up again by
        another create — is ended here.
        """
        session = self._held.get(row.id)
        if session is None or session.serves(row):
            return session
        await self.end(row.id)
        return None

    async def runtime(self, row: SessionRow) -> ManagedSandboxSession | None:
        """The runtime session this worker holds for ``row``, or ``None``; a stale handle is ended (:meth:`serving`)."""
        session = await self.serving(row)
        return None if session is None else session._runtime

    async def end(self, row_id: str) -> None:
        """End the held session ``row_id`` on this worker: its execs killed, its runtime session dropped."""
        session = self._held.pop(row_id, None)
        if session is not None:
            await session.end()

    async def end_around(
        self, row: SessionRow, compute_act: Callable[[ManagedSandboxSession | None], Awaitable[None]]
    ) -> None:
        """End ``row``'s session around the act on its compute.

        The execs this worker's handle started are killed first, ``compute_act`` then runs on the
        runtime session this worker holds for ``row`` (``None`` where it holds none or its handle is
        stale, :meth:`serving`), and the handle is ended last; a kill or a compute act that raises
        leaves a serving handle held.
        """
        session = await self.serving(row)
        if session is not None:
            await session.kill_execs()
        await compute_act(None if session is None else session._runtime)
        await self.end(row.id)
