"""A held act's work runs with its hold renewed: a renewal that fails stops the work, a hold lost stops the renewal."""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import in_virtual_time

from tai42_skeleton.ownership.holds import run_renewing


@pytest.fixture(autouse=True)
def three_second_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "3")
    reset_all_settings()


@in_virtual_time
async def test_work_that_outlasts_the_lease_is_renewed_every_third_of_it_and_no_more_once_it_ends() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    renewed_at: list[float] = []

    async def renew() -> bool:
        renewed_at.append(loop.time() - started)
        return True

    async def work() -> str:
        await asyncio.sleep(3.5)
        return "done"

    assert await run_renewing(renew, work()) == "done"
    await asyncio.sleep(3)

    assert renewed_at == [1.0, 2.0, 3.0]


@in_virtual_time
async def test_a_renewal_that_fails_cancels_the_work_and_is_raised() -> None:
    cancelled = asyncio.Event()

    async def renew() -> bool:
        raise ConnectionError("store down")

    async def work() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(ConnectionError, match="store down"):
        await run_renewing(renew, work())
    assert cancelled.is_set()


@in_virtual_time
async def test_a_hold_found_another_s_stops_the_renewal_and_the_work_runs_to_its_end() -> None:
    renewals: list[bool] = []

    async def renew() -> bool:
        renewals.append(False)
        return False

    async def work() -> str:
        await asyncio.sleep(5)
        return "done"

    assert await run_renewing(renew, work()) == "done"
    assert renewals == [False]
