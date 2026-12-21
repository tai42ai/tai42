"""The process-based fake provider built in-process, for the cases that need its host processes and directories.

The fixture module registers its provider at import, so it is imported against a stub app that
takes the registration. Each provider gets a logical DB of the shared Redis for its ledger, as a
stack does, and a directory of its own for its disks.
"""

from __future__ import annotations

import contextlib
import importlib
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import PreparedEnvironmentRef, SandboxDurability, SandboxNetwork, SandboxSessionSpec
from tai42_kit.sandbox import (
    ComputeHolder,
    ProviderRef,
    SandboxSettings,
    apply_reach,
    permissive_policy,
    put_reach_in_force,
)

from tai42_e2e.topology import Infra
from tai42_e2e_fixtures.sandbox_compute_processes import end_processes_under
from tai42_e2e_fixtures.sandbox_registration import sandbox_registration_taken

#: The image and the home the in-process cases' sessions name; a host process runs no image.
FAKE_IMAGE = "host"
FAKE_HOME = "/home/agent"


def fixture_module() -> ModuleType:
    """The fake provider's module, its import-time registration taken by a stub app."""
    with sandbox_registration_taken():
        return importlib.import_module("tai42_e2e_fixtures.sandbox_provider")


def fake_spec(
    workspace_key: str,
    durability: SandboxDurability = "ephemeral",
    *,
    network: SandboxNetwork = "egress",
    env: dict[str, SecretStr] | None = None,
    ttl_seconds: int | None = 300,
    prepared: PreparedEnvironmentRef | None = None,
    disk_class: str | None = None,
) -> SandboxSessionSpec:
    """A spec of a session on ``workspace_key``, over the environment ``prepared`` and on ``disk_class`` where given."""
    return SandboxSessionSpec(
        image=FAKE_IMAGE if prepared is None else None,
        prepared_environment=prepared,
        workspace_key=workspace_key,
        durability=durability,
        network=network,
        home_path=FAKE_HOME,
        env=env or {},
        ttl_seconds=ttl_seconds,
        disk_class=disk_class,
    )


def compute_holder(ref: ProviderRef) -> ComputeHolder:
    """The holder the ref of a held fake compute names."""
    pid, start_time = ref["holder_pid"], ref["holder_start"]
    assert isinstance(pid, int), ref
    assert isinstance(start_time, int), ref
    return ComputeHolder(pid=pid, start_time=start_time)


@pytest.fixture
async def fake_sandbox(infra: Infra, tmp_path: Path) -> AsyncIterator[Any]:
    """A policy-bound fake provider over its own disks directory and a ledger on its own logical DB.

    Every process of its computes, each compute's holder among them, ends with it; one whose compute was gone fails
    the test as a leak.
    """
    from redis.asyncio import Redis

    idx = infra.redis.allocate_db()
    url = infra.redis.url_for(idx)
    client = Redis.from_url(url, decode_responses=True)

    @contextlib.asynccontextmanager
    async def _ledger_client() -> AsyncIterator[Redis]:
        yield client

    root = tmp_path / "sandbox-fake"
    try:
        sandbox = fixture_module().FakeSandbox(
            root=str(root),
            ledger_client=_ledger_client,
            settings=SandboxSettings(redis_url=url),
        )
        sandbox.bind_policy(permissive_policy())
        await apply_reach(sandbox, dict, tick=False)
        yield sandbox
    finally:
        put_reach_in_force(None)
        await client.aclose()
        infra.redis.release_db(idx)
        leaks = await end_processes_under(root.resolve())
        if leaks:
            pytest.fail("; ".join(process.describe_leak() for process in leaks))
