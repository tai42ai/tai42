"""A live local provider over a root of the test's own, the coordinates its sessions' reach is probed at."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from tai42_kit.sandbox import apply_reach, permissive_policy, put_reach_in_force
from tai42_kit.settings import reset_all_settings

from ._support import Coordinates, LocalSandbox, listening_coordinates


@pytest.fixture(scope="session")
def coordinates() -> Iterator[Coordinates]:
    with listening_coordinates() as listening:
        yield listening


@pytest.fixture
def local_root(tmp_path: Path, coordinates: Coordinates, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The provider's root for the test, the deployment's private network the private listener's address.

    A session's ``PATH`` starts with this process's interpreter's directory, whose ``python3`` makes a prepared
    environment's ``venv``.
    """
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("SANDBOX_LOCAL_ROOT", str(root))
    monkeypatch.setenv("SANDBOX_LOCAL_BASE_PATH", f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("TAI_SANDBOX_INTERNAL_CIDRS", coordinates.internal_cidr)
    reset_all_settings()
    yield root
    reset_all_settings()


@pytest.fixture
async def sandbox(local_root: Path) -> AsyncIterator[LocalSandbox]:
    """A live provider with the most permissive policy bound and its settings' reach in force.

    Every session still on its ledger is destroyed with the test.
    """
    provider = LocalSandbox()
    provider.bind_policy(permissive_policy())
    ended = await apply_reach(provider, dict, tick=False)
    assert not ended, f"the reach's apply ended sessions: {ended}"
    try:
        yield provider
    finally:
        for info in await provider.list_sessions():
            await provider.destroy_session(info.id)
        put_reach_in_force(None)
