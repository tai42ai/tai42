"""Delete integrity over the REAL referees union: a preset delete is BLOCKED (409, every
holder named) while a live SCHEDULE or HOOK still references it, the referees door with
``action=delete`` reports the same holders, and the delete PROCEEDS once the reference is
gone. The fixture plugin referee is registered on the rename seam alone, so it holds no
delete."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.stack import TaiStack

from ._support import (
    create_preset,
    delete_hook,
    delete_raw,
    referees,
    register_hook,
    schedule_preset,
    unschedule,
)

pytestmark = pytest.mark.needs("kind:versioning", "probe-tools")


@pytest.mark.needs("kind:backend")
async def test_schedule_reference_blocks_delete(seams_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    name = uniq("sched")
    schedule_name = uniq("schedule")
    await create_preset(seams_stack, name, schedulable=True)
    await schedule_preset(seams_stack, name, schedule_name)
    try:
        blocked = await delete_raw(seams_stack, name)
        assert blocked.status_code == 409, blocked.text
        error = blocked.json()["error"]
        assert schedule_name in error, error
        assert any(schedule_name in holder for holder in await referees(seams_stack, name, "delete"))
    finally:
        await unschedule(seams_stack, schedule_name)
    proceeded = await delete_raw(seams_stack, name)
    assert proceeded.status_code == 200, proceeded.text


@pytest.mark.needs("setting:ACCESS_CONTROL_ENABLE=false")
async def test_hook_reference_blocks_delete(seams_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    name = uniq("hooked")
    await create_preset(seams_stack, name)
    hook_name = await register_hook(seams_stack, uniq, name)
    try:
        blocked = await delete_raw(seams_stack, name)
        assert blocked.status_code == 409, blocked.text
        assert hook_name in blocked.json()["error"], blocked.text
        assert any(hook_name in holder for holder in await referees(seams_stack, name, "delete"))
    finally:
        await delete_hook(seams_stack, hook_name)
    proceeded = await delete_raw(seams_stack, name)
    assert proceeded.status_code == 200, proceeded.text


@pytest.mark.needs("kind:backend", "setting:fixture-seams")
async def test_referees_door_returns_the_delete_union(seams_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    # One preset held by a live schedule and a hook, and named with the fixture referee's HOLD
    # marker: the delete door returns the schedule and the hook, the delete 409 names both, and
    # the rename-only fixture referee holds nothing here.
    name = uniq("e2e_ref_hold")
    schedule_name = uniq("schedule")
    await create_preset(seams_stack, name, schedulable=True)
    await schedule_preset(seams_stack, name, schedule_name)
    hook_name = await register_hook(seams_stack, uniq, name)
    try:
        holders = await referees(seams_stack, name, "delete")
        assert any(schedule_name in holder for holder in holders), holders
        assert any(hook_name in holder for holder in holders), holders
        assert f"e2e fixture reference to {name!r}" not in holders, holders

        blocked = await delete_raw(seams_stack, name)
        assert blocked.status_code == 409, blocked.text
        error = blocked.json()["error"]
        assert name in error, error
        assert schedule_name in error, error
        assert hook_name in error, error
    finally:
        await unschedule(seams_stack, schedule_name)
        await delete_hook(seams_stack, hook_name)
