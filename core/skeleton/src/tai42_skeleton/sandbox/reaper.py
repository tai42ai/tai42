"""The periodic sandbox reap loop.

One loop runs per serving generation that registered a sandbox provider, at that provider's own
``reap_interval_seconds``. It takes no lock: every act writes only a row it holds
the claim of or one that still stands as the act read it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from tai42_contract.app import tai42_app

logger = logging.getLogger(__name__)


async def run_sandbox_reap_loop() -> None:
    """Run the sandbox's interval acts on a fixed cadence until cancelled.

    A tick with no provider is a benign no-op: a reload that registers none swaps its generation in
    before it cancels this loop.
    """
    interval = tai42_app.sandboxes.require_sandbox().reap_interval_seconds
    while True:
        await asyncio.sleep(interval)
        sandbox = tai42_app.sandboxes.sandbox
        if sandbox is None:
            continue
        for session_id in await _run_act("reap", sandbox.reap):
            logger.info("sandbox reaper: reaped expired session %s", session_id)
        # The recovery logs each of its acts itself.
        await _run_act("recovery", sandbox.recover_orphans)
        for cache_key in await _run_act("retention", sandbox.remove_expired_prepared_environments):
            logger.info("sandbox reaper: removed prepared environment %s", cache_key)


async def _run_act(name: str, act: Callable[[], Awaitable[list[str]]]) -> list[str]:
    """Run one interval act and return what it did; a failure is logged loudly and the tick goes on."""
    try:
        return await act()
    except Exception:
        logger.error("sandbox reaper: the %s act failed; continuing", name, exc_info=True)
        return []
