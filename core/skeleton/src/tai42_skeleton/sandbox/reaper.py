"""The periodic sandbox reap loop.

Started at app start ONLY when a sandbox provider is registered (a no-op door
otherwise, so it is never spawned without a provider), ticking at the bound
provider's own ``reap_interval_seconds``, cancelled cleanly on
shutdown/reload — the same run-until-cancelled discipline as the interactions
expiry reaper. Each tick runs the provider's three interval acts — ``reap`` (every
session past its ``expires_at``), the prepared environments' retention and
``recover_orphans`` — and logs at INFO each act they return; a tick a cancellation cuts
returns none. It takes no lock: every act holds the
key it acts on. A failed act is logged LOUDLY at ERROR with its full cause and the loop
goes on, its other acts included — never a bare swallow, and repeated consecutive
failures keep erroring loudly rather than downgrading.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from tai42_contract.app import tai42_app

logger = logging.getLogger(__name__)


async def run_sandbox_reap_loop() -> None:
    """Run the sandbox's interval acts on a fixed cadence until cancelled.

    Reads the registered provider through the ``app.sandboxes`` facade each tick; a
    tick with no provider is a benign no-op (the task is only spawned with one, but a
    reload could retire it). A cancellation propagates for a clean shutdown exit; a failed
    act is logged loudly and the loop survives to its next act and tick — a silently dead
    reaper is the exact failure mode this task removes.
    """
    interval = tai42_app.sandboxes.require_sandbox().reap_interval_seconds
    while True:
        await asyncio.sleep(interval)
        sandbox = tai42_app.sandboxes.sandbox
        if sandbox is None:
            continue
        await _run_act("reap", sandbox.reap, "reaped expired session %s")
        await _run_act("retention", sandbox.remove_expired_prepared_environments, "removed prepared environment %s")
        await _run_act("recovery", sandbox.recover_orphans, "recovery act: %s")


async def _run_act(name: str, act: Callable[[], Awaitable[list[str]]], message: str) -> None:
    """Run one interval act, logging what it did; a failure is logged loudly and the tick goes on."""
    try:
        done = await act()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.error("sandbox reaper: the %s act failed; continuing", name, exc_info=True)
        return
    for item in done:
        logger.info("sandbox reaper: " + message, item)
