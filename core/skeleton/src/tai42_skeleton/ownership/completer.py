"""The ownership completer: once per interval, every act owed a step or a tell, completed from its record.

A tick passes only while the skeleton store, which holds the acts' records, is configured, read at the
tick. Its lock, a Redis ``SET NX PX`` of the interval's length, spares a second worker's loop a pass inside
one interval and holds nothing once a tick outlasts it: each act's hold and its fence keep two completers
from both writing one record. It takes, one at a time and each once a pass, every transfer not yet told
and every ended principal's record owed a step or a tell whose hold has lapsed, holding each only while
it completes it from where it stopped: a transfer's former owner told, an end's steps run and its
readers told. A failure on one act is that act's, logged, its hold lapsing with the lease so a later
interval takes it again, and the loop goes on; a failure outside an act's completion raises and the loop
restarts at the next tick.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Final, Protocol

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_configured

from tai42_skeleton.app import instance
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.ownership.end_rows import take_owed_end
from tai42_skeleton.ownership.end_steps import complete_end
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.ownership.settings import ownership_complete_settings
from tai42_skeleton.ownership.tells import tell_former_owner
from tai42_skeleton.ownership.transfer_rows import mark_transfer_told, take_untold_transfer

logger = logging.getLogger(__name__)

_LOCK_KEY: Final = "tai42:ownership:complete"


async def _complete_lock(interval: int) -> bool:
    async with client_ctx(RedisClient, ownership_complete_settings().redis) as redis:
        return bool(await redis.set(_LOCK_KEY, secrets.token_hex(8), nx=True, px=interval * 1000))


class _Act(Protocol):
    @property
    def id(self) -> str: ...


async def _each_taken[T: _Act](take: Callable[[str, list[str]], Awaitable[T | None]], holder: str) -> AsyncIterator[T]:
    """Each act ``take`` holds for ``holder``, taken as the one before it is done with, none twice in the pass."""
    passed: list[str] = []
    while (act := await take(holder, passed)) is not None:
        passed.append(act.id)
        yield act


async def complete_once() -> None:
    """One pass over the acts owed, where the skeleton store is configured and this worker took the completer's lock."""
    if not component_store_configured(SKELETON_COMPONENT):
        return
    if not await _complete_lock(ownership_complete_settings().interval_seconds):
        return
    holder = new_holder_token()
    async for transfer in _each_taken(take_untold_transfer, holder):
        try:
            noun = instance.app.ownership.registration(transfer.kind).kind.noun.one
            await tell_former_owner(transfer, noun)
            await mark_transfer_told(transfer.id, holder)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(
                "ownership completer: transfer %s is not yet told; a later interval retries", transfer.id, exc_info=True
            )
    async for end in _each_taken(take_owed_end, holder):
        try:
            await complete_end(end, holder)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(
                "ownership completer: principal end %s is not complete; a later interval retries", end.id, exc_info=True
            )


async def run_ownership_complete_loop() -> None:
    """Run :func:`complete_once` once per ``TAI_OWNERSHIP_COMPLETE_INTERVAL_SECONDS`` until cancelled."""
    while True:
        await asyncio.sleep(ownership_complete_settings().interval_seconds)
        try:
            await complete_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("ownership completer failed; the loop restarts at the next tick", exc_info=True)


__all__ = ["complete_once", "run_ownership_complete_loop"]
