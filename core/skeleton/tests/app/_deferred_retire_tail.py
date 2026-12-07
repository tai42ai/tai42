"""The bounded wait for every deferred retire tail to finish."""

from __future__ import annotations

import asyncio

from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import epoch_retire as epoch_retire_mod


async def deferred_tails_finished(bound_s: float = WAIT_TIMEOUT_S) -> None:
    """Wait for every deferred retire tail to finish; fail with ``TimeoutError`` past ``bound_s``."""
    async with asyncio.timeout(bound_s):
        await asyncio.gather(*epoch_retire_mod._deferred_retire_tasks)
