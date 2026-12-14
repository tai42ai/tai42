"""The sessions' walk over a reload: it walks wherever the provider and the skeleton store now back sessions."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.sessions import SessionRecord
from tai42_kit.settings import reset_all_settings
from tests._process_app import run_in_app_context
from tests.app._interval_loop import LoopPasses, fast_ticks, run_reload

from tai42_skeleton.app.instance import app
from tai42_skeleton.sessions import reaper

pytestmark = pytest.mark.usefixtures("process_env_restored", "ledger_redis")

_NO_PROVIDER: dict[str, Any] = {"default_routers": "none"}
_PROVIDER = {**_NO_PROVIDER, "sandbox_module": "tests.sandbox.registering_provider"}
_OTHER_PROVIDER = {**_NO_PROVIDER, "sandbox_module": "tests.sandbox.registering_other_provider"}


class _Backing:
    """The walks, and whether the skeleton store is configured."""

    def __init__(self, passes: LoopPasses) -> None:
        self.passes = passes
        self.store_configured = True


@pytest.fixture
def backing(monkeypatch: pytest.MonkeyPatch) -> _Backing:
    recorded = _Backing(fast_ticks(monkeypatch, reaper))

    async def locked(_interval: int) -> bool:
        return True

    async def listed() -> list[SessionRecord]:
        await recorded.passes.record()
        return []

    monkeypatch.setattr(reaper, "_walk_lock", locked)
    monkeypatch.setattr(reaper, "_sessions", listed)
    monkeypatch.setattr(reaper, "component_store_configured", lambda _component: recorded.store_configured)
    return recorded


@pytest.fixture
def walks(backing: _Backing) -> LoopPasses:
    return backing.passes


def test_a_provider_that_first_arrives_by_a_reload_gets_the_walk(
    monkeypatch: pytest.MonkeyPatch, walks: LoopPasses
) -> None:
    async def body() -> None:
        await walks.ticked()
        assert walks.ran == []
        await run_reload(monkeypatch, _PROVIDER)
        await walks.reached(lambda: walks.ran != [])
        assert walks.ran[0] is app.sandboxes.sandbox

    run_in_app_context(_NO_PROVIDER, body)


def test_a_reload_that_leaves_no_provider_ends_the_walks(monkeypatch: pytest.MonkeyPatch, walks: LoopPasses) -> None:
    async def body() -> None:
        await walks.reached(lambda: walks.ran != [])
        await run_reload(monkeypatch, _NO_PROVIDER)
        walks.ran.clear()
        await walks.ticked()
        assert walks.ran == []

    run_in_app_context(_PROVIDER, body)


def test_a_reload_that_replaces_the_provider_walks_on_the_new_one(
    monkeypatch: pytest.MonkeyPatch, walks: LoopPasses
) -> None:
    async def body() -> None:
        await run_reload(monkeypatch, _OTHER_PROVIDER)
        replacing = app.sandboxes.sandbox
        assert type(replacing).__name__ == "OtherInMemorySandbox"
        walks.ran.clear()
        await walks.reached(lambda: len(walks.ran) >= 3)
        assert all(provider is replacing for provider in walks.ran)

    run_in_app_context(_PROVIDER, body)


def test_a_walk_a_reload_meets_runs_to_its_end_and_the_next_ones_follow(
    monkeypatch: pytest.MonkeyPatch, walks: LoopPasses
) -> None:
    walks.hold_next = True

    async def body() -> None:
        await walks.held()
        await run_reload(monkeypatch, _PROVIDER)
        assert walks.ended == []
        assert len(walks.ran) == 1
        walks.let_go.set()
        await walks.reached(lambda: app.sandboxes.sandbox in walks.ran)
        assert walks.ended == ["finished"]

    run_in_app_context(_PROVIDER, body)


def test_the_shutdown_cancels_the_walk_that_runs(walks: LoopPasses) -> None:
    walks.hold_next = True

    async def body() -> None:
        await walks.held()

    run_in_app_context(_PROVIDER, body)
    assert walks.ended == ["cancelled"]
    assert app._sessions_reaper_task is None


def test_no_walk_runs_without_the_skeleton_store_and_one_runs_once_it_is_configured(
    backing: _Backing, walks: LoopPasses
) -> None:
    backing.store_configured = False

    async def body() -> None:
        await walks.ticked()
        assert walks.ran == []
        backing.store_configured = True
        await walks.reached(lambda: walks.ran != [])

    run_in_app_context(_PROVIDER, body)


def test_a_reload_s_interval_is_the_one_the_next_tick_waits(monkeypatch: pytest.MonkeyPatch, walks: LoopPasses) -> None:
    monkeypatch.setenv("TAI_SESSIONS_REAP_INTERVAL_SECONDS", "7")
    reset_all_settings()

    async def body() -> None:
        await walks.ticked()
        assert set(walks.intervals) == {7}
        await run_reload(monkeypatch, _PROVIDER, TAI_SESSIONS_REAP_INTERVAL_SECONDS="9")
        walks.intervals.clear()
        await walks.ticked()
        assert set(walks.intervals) == {9}

    run_in_app_context(_PROVIDER, body)
