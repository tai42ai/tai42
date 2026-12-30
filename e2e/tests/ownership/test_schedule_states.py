"""A schedule's two states: its own ``paused``, and the ownership ``enabled`` every owned record has.

Over ``doors_stack`` (backend + scheduler, access control off), on every backend leg:

- the create writes ``paused: false`` beside ``enabled: true``;
- ``backend_pause_schedule`` writes ``paused: true`` and leaves ``enabled`` as it is; a paused
  schedule does not fire, and ``backend_resume_schedule`` writes ``paused: false`` and it fires
  again;
- the backup restore of a paused record writes ``paused: true`` and leaves ``enabled`` as it is;
- on a backend that holds no paused schedule (rq) the pause is refused and the schedule left as
  it is, and the restore of a paused record is refused as an error row.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.mcp import McpClient
from tai42_e2e.stack import TaiStack

from ._ownership_support import (
    FIRING_CADENCE,
    FIRING_INTERVAL_SECONDS,
    SCHEDULES,
    fires_beyond,
    schedule_states,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:backend",
    "setting:backend-scheduler-process",
    "setting:extension:schedule_task",
    "setting:ACCESS_CONTROL_ENABLE=false",
)


async def _row(stack: TaiStack, name: str) -> dict[str, Any]:
    return (await SCHEDULES.listed(stack.api()))[name]


async def _create_firing(stack: TaiStack, name: str) -> None:
    await SCHEDULES.create(stack.api(), name, None, {"cadence": FIRING_CADENCE}, 200)


async def _call(mcp: McpClient, tool: str, arguments: dict[str, Any]) -> Any:
    return (await mcp.call_tool(tool, arguments)).data


async def test_a_create_writes_paused_false_beside_enabled(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    name = slug(uniq, "created")
    await SCHEDULES.create(doors_stack.api(), name, None, {}, 200)

    assert schedule_states(await _row(doors_stack, name)) == (False, True)


async def _assert_pause_cycle(stack: TaiStack, name: str) -> None:
    await wait_for_async(lambda: fires_beyond(stack, name, 0), deadline=30.0, message=f"{name!r} never fired")
    async with stack.mcp() as mcp:
        assert await _call(mcp, "backend_pause_schedule", {"name": name}) == {"status": "paused", "name": name}
    assert schedule_states(await _row(stack, name)) == (True, True)

    # A fire dispatched before the pause may still land; no fire after it does.
    at_pause = len(stack.records(name))
    await wait_absent_async(
        lambda: fires_beyond(stack, name, at_pause + 1),
        window=3 * FIRING_INTERVAL_SECONDS,
        message=f"paused schedule {name!r} fired",
    )
    paused_count = len(stack.records(name))

    async with stack.mcp() as mcp:
        assert await _call(mcp, "backend_resume_schedule", {"name": name}) == {"status": "resumed", "name": name}
    assert schedule_states(await _row(stack, name)) == (False, True)
    await wait_for_async(
        lambda: fires_beyond(stack, name, paused_count),
        deadline=30.0,
        message=f"resumed schedule {name!r} never fired again",
    )


async def _assert_pause_refused(stack: TaiStack, name: str) -> None:
    async with stack.mcp() as mcp:
        result = await mcp.call_tool("backend_pause_schedule", {"name": name}, raise_on_error=False)
    assert result.is_error, result
    assert schedule_states(await _row(stack, name)) == (False, True)


async def test_a_paused_schedule_does_not_fire_until_resumed(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    name = slug(uniq, "paused")
    await _create_firing(doors_stack, name)
    try:
        if doors_stack.infra.variants.backend.holds_paused_schedules:
            await _assert_pause_cycle(doors_stack, name)
        else:
            await _assert_pause_refused(doors_stack, name)
    finally:
        await doors_stack.api().delete(SCHEDULES.resource(name))


@pytest.mark.needs("setting:router:backup")
async def test_a_restore_of_a_paused_record_writes_paused(doors_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    source = slug(uniq, "exported")
    imported = slug(uniq, "imported")
    api = doors_stack.api()
    await SCHEDULES.create(api, source, None, {}, 200)
    export = (await api.request_raw("POST", "/api/backup/export", json={"sections": ["schedules"]})).json()
    (record,) = [row for row in export["sections"]["schedules"] if row["name"] == source]
    document = {**export, "sections": {"schedules": [{**record, "name": imported, "paused": True}]}}
    result = await api.post("/api/backup/import", json={"document": document, "sections": ["schedules"]})
    report = result["sections"]["schedules"]

    if doors_stack.infra.variants.backend.holds_paused_schedules:
        assert (report["created"], report["errors"]) == (1, []), report
        assert schedule_states(await _row(doors_stack, imported)) == (True, True)
    else:
        assert report["created"] == 0, report
        (error,) = report["errors"]
        assert f"(row 0): schedule {imported!r} has paused=True" in error, report
        assert imported not in await SCHEDULES.listed(api)
