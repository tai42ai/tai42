"""The ownership completer over a reload: it passes wherever the skeleton store is now configured."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_kit.db import component_store_configured
from tai42_kit.settings import reset_all_settings
from tests._deployment_env import env_cleared_of, recapture_deployment_env
from tests._process_app import run_in_app_context
from tests.app._interval_loop import LoopPasses, fast_ticks, run_reload

from tai42_skeleton.app.instance import app
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.ownership import completer

pytestmark = pytest.mark.usefixtures("process_env_restored")

_MANIFEST: dict[str, Any] = {"default_routers": "none"}
_PASSWORD = "TAI_DATABASE_DEFAULT_PG_PASSWORD"
_STORE = {_PASSWORD: "pw"}


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> LoopPasses:
    recorded = fast_ticks(monkeypatch, completer)

    async def locked(_interval: int) -> bool:
        return True

    async def take_transfer(_holder: str, _passed: list[str]) -> None:
        await recorded.record()

    async def take_end(_holder: str, _passed: list[str]) -> None:
        return None

    monkeypatch.setattr(completer, "_complete_lock", locked)
    monkeypatch.setattr(completer, "take_untold_transfer", take_transfer)
    monkeypatch.setattr(completer, "take_owed_end", take_end)
    return recorded


@pytest.fixture
def unstored_at_boot(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No skeleton store configured as the process boots, whatever the host's env holds."""
    with env_cleared_of(monkeypatch, (_PASSWORD,)):
        recapture_deployment_env()
        reset_all_settings()
        yield


@pytest.fixture
def stored_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The skeleton store configured as the process boots."""
    monkeypatch.setenv(_PASSWORD, "pw")
    reset_all_settings()


@pytest.mark.usefixtures("unstored_at_boot")
def test_a_store_a_reload_configures_gets_the_completer(monkeypatch: pytest.MonkeyPatch, passes: LoopPasses) -> None:
    async def body() -> None:
        assert not component_store_configured(SKELETON_COMPONENT)
        await run_reload(monkeypatch, _MANIFEST, **_STORE)
        assert component_store_configured(SKELETON_COMPONENT)
        await passes.reached(lambda: passes.ran != [])

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("unstored_at_boot")
def test_a_reload_that_leaves_no_store_ends_the_passes(monkeypatch: pytest.MonkeyPatch, passes: LoopPasses) -> None:
    async def body() -> None:
        await run_reload(monkeypatch, _MANIFEST, **_STORE)
        await passes.reached(lambda: passes.ran != [])
        await run_reload(monkeypatch, _MANIFEST)
        assert not component_store_configured(SKELETON_COMPONENT)
        passes.ran.clear()
        await passes.ticked()
        assert passes.ran == []

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("stored_at_boot")
def test_a_pass_a_reload_meets_runs_to_its_end_and_the_next_ones_follow(
    monkeypatch: pytest.MonkeyPatch, passes: LoopPasses
) -> None:
    passes.hold_next = True

    async def body() -> None:
        await passes.held()
        await run_reload(monkeypatch, _MANIFEST, **_STORE)
        assert passes.ended == []
        assert len(passes.ran) == 1
        passes.let_go.set()
        await passes.reached(lambda: len(passes.ran) >= 2)
        assert passes.ended == ["finished"]

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("stored_at_boot")
def test_the_shutdown_cancels_the_pass_that_runs(passes: LoopPasses) -> None:
    passes.hold_next = True

    run_in_app_context(_MANIFEST, passes.held)
    assert passes.ended == ["cancelled"]
    assert app._ownership_completer_task is None


def test_a_reload_s_interval_is_the_one_the_next_tick_waits(
    monkeypatch: pytest.MonkeyPatch, passes: LoopPasses
) -> None:
    async def body() -> None:
        await run_reload(monkeypatch, _MANIFEST, **_STORE, TAI_OWNERSHIP_COMPLETE_INTERVAL_SECONDS="7")
        passes.intervals.clear()
        await passes.ticked()
        assert set(passes.intervals) == {7}

    run_in_app_context(_MANIFEST, body)
