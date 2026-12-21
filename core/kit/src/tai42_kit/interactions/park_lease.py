"""The drive lease of a parked step: one worker's hold on it while that worker drives it."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Final, cast

from tai42_kit.interactions._park_scripts import RELEASE_SCRIPT, RENEW_SCRIPT
from tai42_kit.interactions._park_types import DriveInProgressError, LeaseLostError

if TYPE_CHECKING:
    from tai42_kit.interactions.park_index import ParkIndex

logger = logging.getLogger(__name__)

# The drive lease's TTL and its heartbeat cadence (three beats per TTL): a crashed holder's lease
# expires within a minute, so a redelivery reclaims and re-drives.
DRIVE_LEASE_SECONDS: Final[int] = 60
DRIVE_LEASE_HEARTBEAT_SECONDS: Final[float] = 20.0


class DriveLease:
    """A step's drive lease: ``SET NX EX`` to win it, a heartbeat while held, a token-checked release.

    Win it by entering (``async with``) or :meth:`acquire`; leave it by exiting or :meth:`close`,
    which stops the heartbeat and releases it unless the step's end consumed it.
    """

    def __init__(self, index: ParkIndex, thread_id: str, step: str) -> None:
        """Prepare a lease on one step; nothing is claimed until :meth:`acquire`."""
        self.index = index
        self.thread_id = thread_id
        self.step = step
        self.token = uuid.uuid4().hex
        self.acquired = False
        self.consumed = False
        self.lost = False
        self.closed = False
        self._heartbeat: asyncio.Task[None] | None = None

    async def acquire(self) -> DriveLease:
        """Win the lease and start its heartbeat.

        Raises:
            DriveInProgressError: Another holder has it.
        """
        if self.acquired:
            raise RuntimeError("a drive lease is acquired once")
        key = self.index.lease_key(self.thread_id, self.step)
        async with self.index._client() as client:
            won = await client.set(key, self.token, nx=True, ex=DRIVE_LEASE_SECONDS)
        if not won:
            raise DriveInProgressError(self.thread_id, self.step)
        self.acquired = True
        self._heartbeat = asyncio.create_task(self._beat(), name=f"park-lease-{self.index.namespace}")
        return self

    async def __aenter__(self) -> DriveLease:
        """Acquire the lease."""
        return await self.acquire()

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the heartbeat and release the lease (a consumed lease is not released again)."""
        await self.close()

    def require_held(self) -> None:
        """Refuse a write this lease guards once it is known not to hold the step.

        Raises:
            LeaseLostError: The lease was never acquired, was consumed, or was lost.
        """
        if not self.acquired or self.consumed or self.lost:
            raise LeaseLostError(self.thread_id, self.step)

    async def holds(self) -> bool:
        """Whether this lease's token still holds the step right now."""
        if not self.acquired or self.consumed:
            return False
        async with self.index._client() as client:
            held = await client.get(self.index.lease_key(self.thread_id, self.step))
        return held == self.token

    async def release(self) -> None:
        """Drop the lease if this token still holds it (a reclaimer's lease is never dropped)."""
        async with self.index._client() as client:
            await cast(
                "Awaitable[int]",
                client.eval(RELEASE_SCRIPT, 1, self.index.lease_key(self.thread_id, self.step), self.token),
            )

    async def close(self) -> None:
        """Stop the heartbeat and release the lease once; a consumed lease has nothing left to release.

        A cancel of the calling task delivered while the heartbeat stops propagates, after the release.
        """
        if self.closed:
            return
        self.closed = True
        try:
            await self._stop_heartbeat()
        finally:
            if self.acquired and not self.consumed:
                await self.release()

    async def mark_consumed(self) -> None:
        """Record that the step's end dropped the lease key; stops the heartbeat so no renew reports it lost."""
        self.consumed = True
        await self._stop_heartbeat()

    async def _stop_heartbeat(self) -> None:
        heartbeat, self._heartbeat = self._heartbeat, None
        if heartbeat is None or heartbeat is asyncio.current_task():
            return
        heartbeat.cancel()
        # ``asyncio.wait`` raises only for a cancel of the calling task, never for the heartbeat's own.
        await asyncio.wait({heartbeat})
        if not heartbeat.cancelled():
            heartbeat.result()

    async def _beat(self) -> None:
        key = self.index.lease_key(self.thread_id, self.step)
        while True:
            await asyncio.sleep(DRIVE_LEASE_HEARTBEAT_SECONDS)
            if self.consumed:
                return
            try:
                async with self.index._client() as client:
                    renewed = await cast(
                        "Awaitable[int]", client.eval(RENEW_SCRIPT, 1, key, self.token, str(DRIVE_LEASE_SECONDS))
                    )
            except Exception:
                self.lost = True
                logger.exception(
                    "the drive lease of thread %r step %r could not be renewed; it is treated as lost",
                    self.thread_id,
                    self.step,
                )
                return
            if not renewed and not self.consumed:
                self.lost = True
                logger.error(
                    "the drive lease of thread %r step %r was taken by another writer while held",
                    self.thread_id,
                    self.step,
                )
                return
