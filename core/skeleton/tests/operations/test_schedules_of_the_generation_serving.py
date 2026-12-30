"""The stored schedules the platform reads are those of the backend the generation serving was started with."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app import tool_referees
from tai42_skeleton.app.epoch import Epoch, build_and_swap_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import NotSupportedError
from tai42_skeleton.operations import schedules as schedules_ops

from .._fakes.mcp_surface import clean_server
from ..app._fixtures.reload import reload_with
from .test_schedules_translation import _CRON, _manifest

pytestmark = pytest.mark.usefixtures("door_context", clean_server.__name__, "access_control_off")

_NO_BACKEND = Manifest.model_validate({})
_OTHER_BACKEND = Manifest.model_validate({"lifecycle_modules": ["tests.app._fixtures.other_schedule_backend"]})


async def _held() -> list[str]:
    """The schedules the referee names as firing ``demo_report``."""
    answer = await tool_referees._schedule_referee(frozenset({"demo_report"}))
    return [holder.name for holder in answer.get("demo_report", [])]


async def _store_nightly() -> None:
    await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=_CRON, schedule_name="nightly")
    assert await _held() == ["nightly"]


async def _assert_no_schedule() -> None:
    with pytest.raises(NotSupportedError):
        await schedules_ops.list_schedules()
    assert await schedules_ops.stored_schedules() == []
    assert await _held() == []


async def test_a_start_without_the_backend_holds_no_schedule_of_the_start_before_it() -> None:
    async with app.app_context(_manifest()):
        await _store_nightly()
    async with app.app_context(_NO_BACKEND):
        await _assert_no_schedule()


async def test_a_reload_that_takes_the_backend_out_takes_its_schedules() -> None:
    async with app.app_context(_manifest()):
        await _store_nightly()
        await reload_with(app, _NO_BACKEND)
        await _assert_no_schedule()


async def test_a_reload_that_changes_the_backend_reads_the_new_ones_schedules() -> None:
    async with app.app_context(_manifest()):
        await _store_nightly()
        await reload_with(app, _OTHER_BACKEND)
        assert await _held() == ["weekly"]


@pytest.mark.parametrize("proposed", [_NO_BACKEND, _OTHER_BACKEND], ids=["no backend", "another backend"])
async def test_a_reload_that_fails_keeps_the_live_backend_s_schedules(proposed: Manifest) -> None:
    async def rebuild(epoch: Epoch) -> None:
        epoch.core = app._build_serving_core()
        await app.lifecycle.reload_registries(proposed)

    async def refuse(_epoch: Epoch) -> Any:
        raise RuntimeError("the build fails after its imports")

    async with app.app_context(_manifest()):
        await _store_nightly()
        with pytest.raises(RuntimeError, match="the build fails after its imports"):
            await build_and_swap_epoch({}, rebuild=rebuild, build_serving_app=refuse, ownership=DeploymentOwnership())
        assert await _held() == ["nightly"]
