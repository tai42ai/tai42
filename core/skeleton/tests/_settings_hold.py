"""A door parked on a gate while the settings generation is retired: the settings it holds across the await."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import pytest
from tai42_kit.clients.base import advance_client_epoch
from tai42_kit.settings import reset_all_settings, sweep_stale_settings
from tai42_kit.time_testing import poll_until, wait_reached

from ._fakes.configuration_race import Pause


async def held_while_parked(
    door: Callable[[], Coroutine[Any, Any, Any]],
    gate: Pause,
    caplog: pytest.LogCaptureFixture,
    *,
    held_types: tuple[str, ...],
    settle: Callable[[], Awaitable[None]] | None = None,
) -> list[Any]:
    """Run ``door`` until it parks on ``gate``, retire the settings generation, sweep, release the door and let it end.

    Returns the swept holders whose settings type ends with one of ``held_types``. ``settle`` runs after the release
    (a drain of root tasks the door started). The door's end is waited for within ``WAIT_TIMEOUT_S`` and not judged:
    in a test's stub world the released door may end in the store's own errors, and the hold, not the door, is the
    question; its exception is read so the loop does not report it unretrieved.
    """
    task = asyncio.create_task(door())
    await wait_reached(gate.reached, "the door parked on the gate")
    try:
        retired = advance_client_epoch()
        reset_all_settings()
        with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
            held = [h for h in sweep_stale_settings(retired) if h.settings_type.endswith(held_types)]
    finally:
        gate.release()
        if settle is not None:
            await settle()
        await poll_until(task.done)
        if not task.cancelled():
            task.exception()
    return held
