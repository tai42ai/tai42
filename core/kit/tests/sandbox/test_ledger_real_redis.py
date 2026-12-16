"""The ledger's cases, the recovery's, a sleep beside a failing end and a prepare's claim against a real Redis.

Selected by the ``integration`` marker and run by the kit's integration leg, which names the
server in ``TAI42_KIT_REAL_REDIS_URL``; a run of this set with the URL unset fails, never skips.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from tai42_contract.sandbox import PreparedEnvironment, SandboxSessionSpec

from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    ledger_on,
    overridden_settings,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_holds import check_a_sleep_and_a_recovery_beside_a_destroy_that_fails
from tai42_kit.sandbox.ledger import LedgerStore
from tai42_kit.sandbox.settings import SandboxSettings
from tai42_kit.time_testing import poll_until

from .environment_ledger_cases import ENVIRONMENT_LEDGER_CASES
from .fakes import FakeSandbox, fake_config
from .ledger_cases import LEDGER_CASES

pytestmark = pytest.mark.integration

REAL_REDIS_ENV = "TAI42_KIT_REAL_REDIS_URL"


@pytest.fixture
async def real_settings() -> AsyncIterator[SandboxSettings]:
    """The ledger's settings on the real server, under a key prefix unique to the test."""
    url = os.environ.get(REAL_REDIS_ENV)
    if not url:
        pytest.fail(f"the sandbox ledger's real-Redis set needs {REAL_REDIS_ENV}: it is unset")
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)
    prefix = f"tai42-kit-test:{uuid.uuid4().hex}:"
    try:
        with ledger_on(client):
            yield SandboxSettings(key_prefix=prefix)
    finally:
        keys = [key async for key in client.scan_iter(match=f"{prefix}*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.mark.parametrize("case", LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_ledger(real_settings: SandboxSettings, case: Callable[[LedgerStore], Awaitable[None]]) -> None:
    await case(LedgerStore(settings=lambda: real_settings))


@pytest.mark.parametrize("case", ENVIRONMENT_LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_environment_ledger(
    real_settings: SandboxSettings, case: Callable[[LedgerStore], Awaitable[None]]
) -> None:
    await case(LedgerStore(settings=lambda: real_settings))


async def test_the_recovery_sleeps_a_running_row_whose_object_is_gone(real_settings: SandboxSettings) -> None:
    sandbox = with_permissive_policy(FakeSandbox(settings=real_settings))
    session = await sandbox.create_session(
        SandboxSessionSpec(
            image="img", workspace_key="real-lost", durability="persistent", ttl_seconds=60, home_path="/home/user"
        )
    )
    sandbox.objects.clear()

    acts = await sandbox.recover_orphans()

    info = await (await sandbox.get_session(session.id)).info()
    assert (info.state, info.state_cause) == ("asleep", "recovered")
    assert info.state_detail is not None
    assert acts == [f"{info.state_detail}: slept it, its disks kept"]


async def test_a_sleep_beside_another_worker_s_failing_destroy_and_a_recovery_reads_slept(
    real_settings: SandboxSettings,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox(settings=real_settings))
    await check_a_sleep_and_a_recovery_beside_a_destroy_that_fails(sandbox, fake_config(sandbox))


_DEFINITION = PreparedEnvironment(image="img:real", home_path="/home/user")


async def test_a_slow_prepare_keeps_its_claim_and_a_second_preparer_reads_its_environment(
    real_settings: SandboxSettings,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox(settings=real_settings))
    peer = with_permissive_policy(sandbox.peer())
    with (
        overridden_settings(sandbox, prepare_timeout_seconds=0.3, prepare_poll_seconds=0.02),
        overridden_settings(peer, prepare_timeout_seconds=0.3, prepare_poll_seconds=0.02),
        wrapped_primitive(sandbox, "_prepare_environment", delayed(1.0)),
    ):
        first = asyncio.ensure_future(sandbox.prepare_environment(_DEFINITION))

        async def _the_first_holds_its_claim() -> bool:
            return bool(await sandbox.environment_ledger.list_rows())

        await poll_until(_the_first_holds_its_claim)
        second = await peer.prepare_environment(_DEFINITION)
        assert await first == second
    assert (sandbox.prepare_calls, peer.prepare_calls) == (1, 0)


async def test_a_stopped_preparer_s_claim_lapses_and_the_next_prepares(real_settings: SandboxSettings) -> None:
    sandbox = with_permissive_policy(FakeSandbox(settings=real_settings))
    assert await sandbox.environment_ledger.take_free(_DEFINITION.cache_key, Claim.new(0.1))
    await asyncio.sleep(0.3)
    assert (await sandbox.prepare_environment(_DEFINITION)).cache_key == _DEFINITION.cache_key
    assert sandbox.prepare_calls == 1
    [row] = await sandbox.environment_ledger.list_rows()
    assert (row.state, row.claim) == ("ready", None)
