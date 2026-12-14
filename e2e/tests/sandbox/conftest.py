"""The process-based fake provider built in-process, for the cases that need its host processes and directories, and
a home of the scripted engine's own.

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
from tai42_contract.app import tai42_app
from tai42_kit.sandbox import permissive_policy

from tai42_e2e.topology import Infra

from ._engine_home import EngineHome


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


@pytest.fixture
async def fake_sandbox(infra: Infra, tmp_path: Path) -> AsyncIterator[Any]:
    """A policy-bound fake provider over its own disks directory and a ledger on its own logical DB."""
    from redis.asyncio import Redis

    idx = infra.redis.allocate_db()
    client = Redis.from_url(infra.redis.url_for(idx), decode_responses=True)

    @contextlib.asynccontextmanager
    async def _ledger_client() -> AsyncIterator[Redis]:
        yield client

    try:
        sandbox = fixture_module().FakeSandbox(root=str(tmp_path / "sandbox-fake"), ledger_client=_ledger_client)
        sandbox.bind_policy(permissive_policy())
        yield sandbox
    finally:
        await client.aclose()
        infra.redis.release_db(idx)


@pytest.fixture
async def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[EngineHome]:
    """A home deeper than the 107 bytes a socket's path may have, as a fake sandbox's home disk is."""
    root = tmp_path / ("deep" * 27)
    root.mkdir()
    engine_home = EngineHome(root, monkeypatch)
    try:
        yield engine_home
    finally:
        await engine_home.end()
