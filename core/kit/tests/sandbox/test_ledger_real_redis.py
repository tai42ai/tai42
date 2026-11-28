"""The ledger's cases, the recovery's and the claims' lapse against a real Redis: its Lua, its clock, its expiry.

Selected by the ``integration`` marker and run by the kit's integration leg, which names the
server in ``TAI42_KIT_REAL_REDIS_URL``; a run of this set with the URL unset fails, never skips.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxSessionSpec

from tai42_kit.sandbox import ledger as ledger_module
from tai42_kit.sandbox import permissive_policy
from tai42_kit.sandbox.ledger import LedgerStore, SessionLedger
from tai42_kit.sandbox.settings import SandboxSettings

from .fakes import FakeSandbox
from .ledger_cases import LEDGER_CASES

pytestmark = pytest.mark.integration

REAL_REDIS_ENV = "TAI42_KIT_REAL_REDIS_URL"


@pytest.fixture
async def real_settings(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SandboxSettings]:
    """The ledger's settings on the real server, under a key prefix unique to the test."""
    url = os.environ.get(REAL_REDIS_ENV)
    if not url:
        pytest.fail(f"the sandbox ledger's real-Redis set needs {REAL_REDIS_ENV}: it is unset")
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)

    @contextlib.asynccontextmanager
    async def _client(_settings: Any) -> AsyncIterator[Any]:
        yield client

    monkeypatch.setattr(ledger_module, "default_ledger_client", _client)
    prefix = f"tai42-kit-test:{uuid.uuid4().hex}:"
    try:
        yield SandboxSettings(key_prefix=prefix)
    finally:
        keys = [key async for key in client.scan_iter(match=f"{prefix}*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.mark.parametrize("case", LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_ledger(real_settings: SandboxSettings, case: Callable[[SessionLedger], Awaitable[None]]) -> None:
    await case(SessionLedger(LedgerStore(settings=lambda: real_settings)))


async def test_a_walk_recovers_a_running_row_whose_object_is_gone(real_settings: SandboxSettings) -> None:
    sandbox = FakeSandbox(settings=real_settings)
    sandbox.bind_policy(permissive_policy())
    session = await sandbox.create_session(
        SandboxSessionSpec(image="img", workspace_key="real-lost", durability="persistent", ttl_seconds=60)
    )
    await sandbox.held_sessions.end(session.id)
    sandbox.objects.clear()

    acts = await sandbox.recover_orphans()

    info = await (await sandbox.get_session(session.id)).info()
    assert (info.state, info.state_cause) == ("asleep", "recovered")
    assert info.state_detail is not None
    assert acts == [f"{info.state_detail}: slept it, its disks kept"]
