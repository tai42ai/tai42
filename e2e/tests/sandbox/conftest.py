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
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import PreparedEnvironmentRef, SandboxDurability, SandboxNetwork, SandboxSessionSpec
from tai42_kit.sandbox import SandboxSettings, apply_reach, permissive_policy, put_reach_in_force

from tai42_e2e.topology import Infra

#: The image and the home the in-process cases' sessions name; a host process runs no image.
FAKE_IMAGE = "host"
FAKE_HOME = "/home/agent"


class _StubSandboxes:
    def register_sandbox(self, cls: type) -> type:
        return cls


class _StubApp:
    def __init__(self) -> None:
        self.sandboxes = _StubSandboxes()


def fixture_module() -> ModuleType:
    """The fake provider's module, its import-time registration taken by a stub app."""
    with tai42_app.bound(_StubApp()):
        return importlib.import_module("tai42_e2e_fixtures.sandbox_provider")


def fake_spec(
    workspace_key: str,
    durability: SandboxDurability = "ephemeral",
    *,
    network: SandboxNetwork = "egress",
    env: dict[str, SecretStr] | None = None,
    ttl_seconds: int | None = 300,
    prepared: PreparedEnvironmentRef | None = None,
) -> SandboxSessionSpec:
    """A spec of a session on ``workspace_key``, over the environment ``prepared`` where given."""
    return SandboxSessionSpec(
        image=FAKE_IMAGE if prepared is None else None,
        prepared_environment=prepared,
        workspace_key=workspace_key,
        durability=durability,
        network=network,
        home_path=FAKE_HOME,
        env=env or {},
        ttl_seconds=ttl_seconds,
    )


@pytest.fixture
async def fake_sandbox(infra: Infra, tmp_path: Path) -> AsyncIterator[Any]:
    """A policy-bound fake provider over its own disks directory and a ledger on its own logical DB."""
    from redis.asyncio import Redis

    idx = infra.redis.allocate_db()
    url = infra.redis.url_for(idx)
    client = Redis.from_url(url, decode_responses=True)

    @contextlib.asynccontextmanager
    async def _ledger_client() -> AsyncIterator[Redis]:
        yield client

    try:
        sandbox = fixture_module().FakeSandbox(
            root=str(tmp_path / "sandbox-fake"),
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
