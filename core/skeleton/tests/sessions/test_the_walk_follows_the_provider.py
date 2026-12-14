"""The sessions' walk over a reload: it walks wherever the provider and the skeleton store now back sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import Sandbox
from tai42_contract.sessions import SessionRecord
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._process_app import run_in_app_context
from tests.app._stored_config import stub_stored_config

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.sessions import reaper

pytestmark = pytest.mark.usefixtures("process_env_restored", "ledger_redis")

_NO_PROVIDER: dict[str, Any] = {"default_routers": "none"}
_PROVIDER = {**_NO_PROVIDER, "sandbox_module": "tests.sandbox.registering_provider"}
_OTHER_PROVIDER = {**_NO_PROVIDER, "sandbox_module": "tests.sandbox.registering_other_provider"}


class _Walks:
    """The walks of the process: the provider live at each, the next one held on request, the ticks counted."""

    def __init__(self) -> None:
        self.store_configured = True
        self.ticks = 0
        self.ran: list[Sandbox | None] = []
        self.intervals: list[float] = []
        self.hold_next = False
        self.holding = asyncio.Event()
        self.let_go = asyncio.Event()
        self.ended: list[str] = []

    async def listed(self) -> list[SessionRecord]:
        self.ran.append(tai42_app.sandboxes.sandbox)
        if self.hold_next:
            self.hold_next = False
            self.holding.set()
            try:
                await self.let_go.wait()
            except asyncio.CancelledError:
                self.ended.append("cancelled")
                raise
            self.ended.append("finished")
        return []

    async def ticked(self, times: int = 3) -> None:
        """Wait until the loop went through ``times`` whole ticks more."""
        until = self.ticks + times + 1
        await self.reached(lambda: self.ticks >= until)

    async def reached(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not condition():
                await asyncio.sleep(0.005)


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch) -> _Walks:
    recorded = _Walks()
    real_sleep = asyncio.sleep

    class _FastTicks:
        """The module's asyncio, its sleep a short one that records the interval asked for."""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, seconds: float) -> None:
            recorded.ticks += 1
            recorded.intervals.append(seconds)
            await real_sleep(0.01)

    async def locked(_interval: int) -> bool:
        return True

    monkeypatch.setattr(reaper, "asyncio", _FastTicks())
    monkeypatch.setattr(reaper, "_walk_lock", locked)
    monkeypatch.setattr(reaper, "_sessions", recorded.listed)
    monkeypatch.setattr(reaper, "component_store_configured", lambda _component: recorded.store_configured)
    return recorded


async def _reload(monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any], **env: str) -> None:
    """Run a real reload on ``manifest`` and the stored ``env``."""
    stub_stored_config(monkeypatch, manifest=dict(manifest), env={"ACCESS_CONTROL_ENABLE": "false", **env})
    await reload_gate.run(app.admin.reload_config, reimports=True)


def test_a_provider_that_first_arrives_by_a_reload_gets_the_walk(
    monkeypatch: pytest.MonkeyPatch, walks: _Walks
) -> None:
    async def body() -> None:
        await walks.ticked()
        assert walks.ran == []
        await _reload(monkeypatch, _PROVIDER)
        await walks.reached(lambda: walks.ran != [])
        assert walks.ran[0] is app.sandboxes.sandbox

    run_in_app_context(_NO_PROVIDER, body)


def test_a_reload_that_leaves_no_provider_ends_the_walks(monkeypatch: pytest.MonkeyPatch, walks: _Walks) -> None:
    async def body() -> None:
        await walks.reached(lambda: walks.ran != [])
        await _reload(monkeypatch, _NO_PROVIDER)
        walks.ran.clear()
        await walks.ticked()
        assert walks.ran == []

    run_in_app_context(_PROVIDER, body)


def test_a_reload_that_replaces_the_provider_walks_on_the_new_one(
    monkeypatch: pytest.MonkeyPatch, walks: _Walks
) -> None:
    async def body() -> None:
        await _reload(monkeypatch, _OTHER_PROVIDER)
        replacing = app.sandboxes.sandbox
        assert type(replacing).__name__ == "OtherInMemorySandbox"
        walks.ran.clear()
        await walks.reached(lambda: len(walks.ran) >= 3)
        assert all(provider is replacing for provider in walks.ran)

    run_in_app_context(_PROVIDER, body)


def test_a_walk_a_reload_meets_runs_to_its_end_and_the_next_ones_follow(
    monkeypatch: pytest.MonkeyPatch, walks: _Walks
) -> None:
    walks.hold_next = True

    async def body() -> None:
        await asyncio.wait_for(walks.holding.wait(), timeout=WAIT_TIMEOUT_S)
        await _reload(monkeypatch, _PROVIDER)
        assert walks.ended == []
        assert len(walks.ran) == 1
        walks.let_go.set()
        await walks.reached(lambda: app.sandboxes.sandbox in walks.ran)
        assert walks.ended == ["finished"]

    run_in_app_context(_PROVIDER, body)


def test_the_shutdown_cancels_the_walk_that_runs(walks: _Walks) -> None:
    walks.hold_next = True

    async def body() -> None:
        await asyncio.wait_for(walks.holding.wait(), timeout=WAIT_TIMEOUT_S)

    run_in_app_context(_PROVIDER, body)
    assert walks.ended == ["cancelled"]
    assert app._sessions_reaper_task is None


def test_no_walk_runs_without_the_skeleton_store_and_one_runs_once_it_is_configured(walks: _Walks) -> None:
    walks.store_configured = False

    async def body() -> None:
        await walks.ticked()
        assert walks.ran == []
        walks.store_configured = True
        await walks.reached(lambda: walks.ran != [])

    run_in_app_context(_PROVIDER, body)


def test_a_reload_s_interval_is_the_one_the_next_tick_waits(monkeypatch: pytest.MonkeyPatch, walks: _Walks) -> None:
    monkeypatch.setenv("TAI_SESSIONS_REAP_INTERVAL_SECONDS", "7")
    reset_all_settings()

    async def body() -> None:
        await walks.ticked()
        assert set(walks.intervals) == {7}
        await _reload(monkeypatch, _PROVIDER, TAI_SESSIONS_REAP_INTERVAL_SECONDS="9")
        walks.intervals.clear()
        await walks.ticked()
        assert set(walks.intervals) == {9}

    run_in_app_context(_PROVIDER, body)
