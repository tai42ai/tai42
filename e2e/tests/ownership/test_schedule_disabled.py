"""A schedule an administrator disables does not fire, whatever its own ``paused``.

Over ``access_controlled_doors_stack`` (backend + scheduler, access control on), an editor account's key makes a
schedule firing every ``FIRING_INTERVAL_SECONDS`` and the stack's root administrator disables it through the
ownership door, on every backend leg:

- disabled and not paused, it fires no more, and fires again once enabled;
- on a backend that holds a pause, disabled and paused it fires no more, and its enable leaves its pause as it is.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.seeding import SeededKey
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing

from ._ownership_support import (
    FIRING_CADENCE,
    FIRING_INTERVAL_SECONDS,
    SCHEDULES,
    as_key,
    fires_beyond,
    schedule_states,
    seed_principal,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:backend",
    "setting:seeded-access-control",
    "setting:backend-scheduler-process",
    "setting:extension:schedule_task",
)


async def _states_of(stack: TaiStack, maker: SeededKey, name: str) -> tuple[bool, bool]:
    return schedule_states((await SCHEDULES.listed(as_key(stack, maker)))[name])


async def _fires_again(stack: TaiStack, name: str, why: str) -> None:
    seen = len(stack.records(name))
    await wait_for_async(lambda: fires_beyond(stack, name, seen), deadline=30.0, message=f"{why} {name!r} never fired")


async def _fires_no_more(stack: TaiStack, name: str, why: str) -> None:
    # A fire dispatched before the act may still land; no fire after it does.
    seen = len(stack.records(name))
    await wait_absent_async(
        lambda: fires_beyond(stack, name, seen + 1), window=3 * FIRING_INTERVAL_SECONDS, message=f"{why} {name!r} fired"
    )


async def _paused_by_its_owner(stack: TaiStack, maker: SeededKey, name: str) -> Any:
    async with stack.mcp(auth=maker.token) as mcp:
        return (await mcp.call_tool("backend_pause_schedule", {"name": name})).data


async def test_a_disabled_schedule_does_not_fire_whatever_its_pause(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "disabled")
    await SCHEDULES.create(as_key(stack, maker), name, maker.key_id, {"cadence": FIRING_CADENCE}, 200)
    try:
        await _fires_again(stack, name, "schedule")

        await act_on_team_thing(root, SCHEDULES.kind_key, name, "disable")
        assert await _states_of(stack, maker, name) == (False, False)
        await _fires_no_more(stack, name, "disabled schedule")
        await act_on_team_thing(root, SCHEDULES.kind_key, name, "enable")
        await _fires_again(stack, name, "enabled schedule")

        if stack.infra.variants.backend.holds_paused_schedules:
            assert await _paused_by_its_owner(stack, maker, name) == {"status": "paused", "name": name}
            await act_on_team_thing(root, SCHEDULES.kind_key, name, "disable")
            assert await _states_of(stack, maker, name) == (True, False)
            await _fires_no_more(stack, name, "disabled paused schedule")
            await act_on_team_thing(root, SCHEDULES.kind_key, name, "enable")
            assert await _states_of(stack, maker, name) == (True, True)
    finally:
        await as_key(stack, maker).delete(SCHEDULES.resource(name))
