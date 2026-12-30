"""A job's profile apply and another job's config write that waits for it, both run in the worker process.

A backend job reaches both doors through a projected operation tool: the ``apply_profile``
operation (``ConfigService.apply_replace_env``) and the ``write_env`` operation
(``ConfigService.apply_env_change``), run by name by the job (a schedule fire, an
``async_task`` branch or a callback's follow-up tool). An in-process pool runs each job inside
a fork-gate job span. The profile apply rebuilds under the write exclusion; the write that
arrives meanwhile waits on that exclusion with its own job span open.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from tai42_kit.fork_gate import fork_gate
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from ._write_lock_world import WriteLockWorld

_JOB_SPAN_WAIT = 60.0


async def test_a_jobs_profile_apply_does_not_wait_on_a_job_queued_behind_its_write_exclusion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The profile apply's rebuild starts at once, with no quiesce error, while the other job's
    write waits for the apply's write exclusion; the write then runs after the apply."""
    world = WriteLockWorld(monkeypatch)
    holds_the_exclusion, write_queued = asyncio.Event(), asyncio.Event()
    build_entered = asyncio.Event()

    async def inside_the_exclusion() -> None:
        world.during = None
        holds_the_exclusion.set()
        await park_until(write_queued)

    world.during = inside_the_exclusion

    async def profile_job() -> Any:
        async with fork_gate.job_span_async(timeout=_JOB_SPAN_WAIT):
            return await world.apply_profile(world.service(), {"M_PICK": "m__b"}, world.build(entered=build_entered))

    write_span_open = asyncio.Event()

    async def write_job() -> Any:
        async with fork_gate.job_span_async(timeout=_JOB_SPAN_WAIT):
            write_span_open.set()
            return await world.service().apply_env_change({"OTHER": "v"})

    with caplog.at_level(logging.ERROR, logger="tai42_kit.fork_gate"):
        profile = asyncio.create_task(profile_job())
        await wait_reached(holds_the_exclusion, "the profile apply's write exclusion")
        write = asyncio.create_task(write_job())
        await wait_reached(write_span_open, "the write's job span")
        # The write's span parks as the write waits on the exclusion: the profile's is the one span left open.
        await poll_until(lambda: fork_gate.live_spans == 1)
        write_queued.set()

        await asyncio.wait_for(build_entered.wait(), WAIT_TIMEOUT_S)
        await asyncio.wait_for(asyncio.gather(profile, write), WAIT_TIMEOUT_S)

    assert world.log == ["replace_env", "write_env"]
    assert not caplog.records
    assert not fork_gate.blocked
