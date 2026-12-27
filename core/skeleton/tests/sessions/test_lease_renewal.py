"""A holder's renewal: every third of the session lease as it is set at each wait, until the hold is another's or a
renewal fails."""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import in_virtual_time

from tai42_skeleton.sessions.lease_renewal import renew_every_third


@pytest.fixture(autouse=True)
def three_second_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "3")
    reset_all_settings()


@in_virtual_time
async def test_a_holder_renews_every_third_of_the_lease_until_the_hold_is_another_s() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    renewed_at: list[float] = []

    async def renew() -> bool:
        renewed_at.append(loop.time() - started)
        return len(renewed_at) < 3

    await renew_every_third(renew)

    assert renewed_at == [1.0, 2.0, 3.0]


@in_virtual_time
async def test_a_renewal_that_fails_is_raised() -> None:
    async def renew() -> bool:
        raise ConnectionError("store down")

    with pytest.raises(ConnectionError, match="store down"):
        await renew_every_third(renew)


@in_virtual_time
async def test_a_lease_changed_between_two_renewals_is_the_next_wait_s(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    renewed_at: list[float] = []

    async def renew() -> bool:
        renewed_at.append(loop.time() - started)
        monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "6")
        reset_all_settings()
        return len(renewed_at) < 3

    await renew_every_third(renew)

    assert renewed_at == [1.0, 3.0, 5.0]
