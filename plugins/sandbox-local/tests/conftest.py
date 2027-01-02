"""Bind a recording stub app to the ``tai42_app`` handle before the plugin is
imported, and build a ``LocalSandbox`` over a temp root, the host's tools and the specs it runs.

The plugin registers its provider through ``tai42_app`` at import time; binding the
stub here (at collection time, before any test imports the plugin) captures that
registration. The host's tools are the stand-ins of :mod:`fake_host`, the only ones found,
so a session's compute is a holder that makes no namespace and every exec runs on the host.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fakeredis
import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxDurability, SandboxNetwork, SandboxSessionSpec
from tai42_kit.process_testing import process_has_ended
from tai42_kit.sandbox import ClaimRenewal, ProviderRef
from tai42_kit.sandbox.conformance_harness import ledger_on, no_claim_to_lose, with_permissive_policy
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.open_reach_testing import open_reach_in_force
from tai42_kit.time_testing import poll_until

from .fake_host import FakeHost, install_fake_tools

if TYPE_CHECKING:
    from tai42_sandbox_local.provider import LocalSandbox


class StubSandboxes:
    def __init__(self) -> None:
        self.registered: type | None = None

    def register_sandbox(self, cls: type) -> type:
        self.registered = cls
        return cls


class StubApp:
    def __init__(self) -> None:
        self.sandboxes = StubSandboxes()


# Bound before anything imports the provider, whose import registers it.
_stub_app = StubApp()
tai42_app.bind(_stub_app)


@pytest.fixture(autouse=True)
def ledger_redis() -> Iterator[fakeredis.FakeAsyncRedis]:
    """Every sandbox the test builds keeps its ledger on one in-process Redis with Lua, as two workers share one."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(redis):
        yield redis


@pytest.fixture(autouse=True)
def open_reach() -> Iterator[None]:
    """Every test runs with the open reach in force."""
    with open_reach_in_force():
        yield


@pytest.fixture
def fake_host(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeHost]:
    """The stand-in tools, the only ones the provider finds, and the only ones on this process's ``PATH``.

    Every holder they started that still runs is ended with the test.
    """
    host = install_fake_tools(tmp_path_factory.mktemp("bin"))
    monkeypatch.setenv("PATH", str(host.bin))
    monkeypatch.setattr("tai42_sandbox_local.host_tools._SYSTEM_DIRECTORIES", ())
    yield host
    host.end_holders()


@pytest.fixture
def stand_in_path(fake_host: FakeHost, local_root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The ``PATH`` a session's command runs on, the stand-in tools first; returned as the setting holds it."""
    from tai42_kit.settings import reset_all_settings

    from tai42_sandbox_local.settings import sandbox_local_settings

    path = f"{fake_host.bin}:{sandbox_local_settings().base_path}"
    monkeypatch.setenv("SANDBOX_LOCAL_BASE_PATH", path)
    reset_all_settings()
    return path


@pytest.fixture
def stub_app() -> StubApp:
    return _stub_app


@pytest.fixture
def local_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point ``SANDBOX_LOCAL_ROOT`` at a fresh temp dir for the test, and reset the
    settings cache so the provider reads it."""
    from tai42_kit.settings import reset_all_settings

    root = tmp_path / "sbx-root"
    root.mkdir()
    monkeypatch.setenv("SANDBOX_LOCAL_ROOT", str(root))
    reset_all_settings()
    yield root
    reset_all_settings()


def local_sandbox() -> LocalSandbox:
    """A ``LocalSandbox`` with a permissive policy bound, so only a provider inability, never the policy chokepoint,
    rejects a spec."""
    from tai42_sandbox_local.provider import LocalSandbox  # imported after the stub app binds

    return with_permissive_policy(LocalSandbox())


@pytest.fixture
def sandbox(local_root: Path, fake_host: FakeHost) -> LocalSandbox:
    """A live :func:`local_sandbox` over the test's root and the stand-in tools."""
    return local_sandbox()


def session_spec(**fields: Any) -> SandboxSessionSpec:
    """An ephemeral ``egress`` spec on ``host`` under the key ``ws`` with no isolation, ``fields`` set over it."""
    spec: dict[str, Any] = {
        "image": "host",
        "workspace_key": "ws",
        "durability": "ephemeral",
        "network": "egress",
        "isolation": "none",
        "home_path": "/home/user",
        "ttl_seconds": 300,
    }
    spec.update(fields)
    return SandboxSessionSpec(**spec)


def session_row(
    key: str = "ws", *, durability: SandboxDurability = "ephemeral", network: SandboxNetwork = "egress"
) -> SessionRow:
    """The ledger row a create of :func:`session_spec` on ``key`` serves."""
    return SessionRow(
        id=f"sbx-{key}",
        workspace_key=key,
        state="creating",
        durability=durability,
        state_cause=None,
        state_detail=None,
        image="host",
        cache_key=None,
        spec_digest="sha256:0",
        network=network,
        isolation="none",
        cpu=None,
        memory_mb=None,
        home_path="/home/user",
        ttl_seconds=300,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        provider_ref=None,
    )


async def create_compute(
    sandbox: LocalSandbox,
    row: SessionRow | None = None,
    renew: ClaimRenewal = no_claim_to_lose,
    **spec: Any,
) -> ProviderRef:
    """The compute ``sandbox`` creates for ``row``, its spec :func:`session_spec` with ``spec`` set over it."""
    row = row or session_row()
    made = session_spec(workspace_key=row.workspace_key, durability=row.durability, network=row.network, **spec)
    return await sandbox._create_compute(row, made, ("192.0.2.7",), None, renew)


async def all_ended(pids: list[int]) -> None:
    """Return once none of ``pids`` stands: a holder killed with the process it was started by ends after it."""
    await poll_until(lambda: all(process_has_ended(pid) for pid in pids))
