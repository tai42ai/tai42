"""The periodic sandbox reap loop.

One loop runs per serving generation that registered a sandbox provider, at that provider's own
``reap_interval_seconds``. It takes no lock but the network reach's own: every other act writes
only a row it holds the claim of or one that still stands as the act read it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable

from tai42_contract.app import tai42_app
from tai42_kit.sandbox import apply_reach

from tai42_skeleton.sandbox.registry import installed_engine_hosts, registered_managed_sandbox

logger = logging.getLogger(__name__)


async def run_sandbox_reap_loop() -> None:
    """Run the sandbox's interval acts on a fixed cadence until cancelled.

    A tick with no provider is a benign no-op: a reload that registers none swaps its generation in
    before it cancels this loop.
    """
    interval = tai42_app.sandboxes.require_sandbox().reap_interval_seconds
    while True:
        await asyncio.sleep(interval)
        sandbox = registered_managed_sandbox()
        if sandbox is None:
            continue
        for session_id in await _run_act("reap", sandbox.reap):
            logger.info("sandbox reaper: reaped expired session %s", session_id)
        # The recovery logs each of its acts itself.
        await _run_act("recovery", sandbox.recover_orphans)
        for cache_key in await _run_act("retention", sandbox.remove_expired_prepared_environments):
            logger.info("sandbox reaper: removed prepared environment %s", cache_key)
        # The reach's build logs each entry and each session it ends itself.
        await _run_act("reach", functools.partial(apply_reach, sandbox, installed_engine_hosts, tick=True))


async def _run_act(name: str, act: Callable[[], Awaitable[list[str]]]) -> list[str]:
    """Run one interval act and return what it did; a failure is logged loudly and the tick goes on."""
    try:
        return await act()
    except Exception:
        logger.error("sandbox reaper: the %s act failed; continuing", name, exc_info=True)
        return []
