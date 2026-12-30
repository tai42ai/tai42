"""The worker stand-ins: the lifecycle's readiness latch and fleet-work span, the tools facet's
recorded runs and replies, the interactions facet's binds and visits, the stored-template render,
the fire store's rows and errors, the counting monitoring writer and the threaded host loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, StoredSchedule
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import StateContext
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_contract.tools import RetryLevel

from tai42_kit.backend.stored_schedules import schedule_store
from tai42_kit.backend.testing import (
    CountingMonitoring,
    RecordingFireInteractions,
    RecordingFireStore,
    RecordingWorkerTools,
    StoredTemplates,
    WorkerLifecycle,
    host_loop_on_thread,
    schedule_store_on,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.state_context import current_state_context

from .surface_fakes import surface_settings

_SCHEDULE = StoredSchedule(
    name="any",
    cadence=IntervalCadence(every=60),
    paused=False,
    ownership=ScheduleOwnership(owner="alice", visibility="private", enabled=True, shared_with=None),
)


async def test_the_lifecycle_is_ready_and_marks_its_fleet_work_span() -> None:
    lifecycle = WorkerLifecycle()
    await lifecycle.wait_until_ready()
    async with lifecycle.waiting_on_fleet_work():
        assert lifecycle.waiting_on_fleet is True
    with lifecycle.admitted_job():
        pass
    assert (lifecycle.waiting_on_fleet, lifecycle.fleet_waits) == (False, 1)


async def test_a_tool_run_is_recorded_and_answered_through_its_reply() -> None:
    tools = RecordingWorkerTools()
    tools.run_result = "done"
    assert await tools.run_tool("echo", {"a": 1}, offload_sync=True, retry=RetryLevel.NEVER) == "done"
    tools.run_error = RuntimeError("tool failed")
    with pytest.raises(RuntimeError, match="tool failed"):
        await tools.run_tool("echo", {})

    async def reply(key: str, arguments: dict[str, Any]) -> str:
        return f"{key} replied"

    tools.reply = reply
    assert await tools.run_tool("other", {}) == "other replied"
    assert tools.run_calls == [("echo", {"a": 1}), ("echo", {}), ("other", {})]
    assert tools.retries == [RetryLevel.NEVER, RetryLevel.NEVER_REACHED, RetryLevel.NEVER_REACHED]
    assert (tools.offloads, tools.detached_seen, tools.bounded_seen) == ([True, False, False], [False] * 3, [False] * 3)


async def test_a_visit_runs_its_start_and_a_set_sentinel_parks_it() -> None:
    interactions = RecordingFireInteractions()

    async def start(extras: dict[str, Any]) -> str:
        return "ran"

    visit = {
        "cancel": [],
        "resume": [],
        "extras": {},
        "state_binding": None,
        "binding_owner": None,
        "receives_outcome": False,
    }
    outcome = await interactions.visit(target_name="t", start=start, **visit)
    assert (outcome.kind, outcome.result, interactions.visit_calls[0].started) == ("result", "ran", True)
    interactions.park_sentinel = sentinel = SuspendedInteraction(interaction_id="i1", resume_owner=None)
    assert (await interactions.visit(target_name="t", start=None, **visit)).suspended is sentinel
    assert await interactions.list_parked_for("context") == []
    assert interactions.parked_contexts == ["context"]


async def test_the_fire_binds_record_their_door_and_the_continuation_deposits_its_context() -> None:
    interactions = RecordingFireInteractions()
    async with interactions.bound_execution_identity_for_fire("svc", "fp", owner="alice"):
        pass
    context = StateContext(door="schedule", candidates=None, thread="t1")
    async with interactions.continuation_job_frame("svc", "fp", context):
        deposited = current_state_context()
    assert interactions.binds == [("schedule", "svc", "fp"), ("continuation", "svc", "fp")]
    assert interactions.fire_owners == ["alice"]
    assert deposited == context.model_copy(update={"door": "continuation"})


async def test_the_record_frames_are_in_force_for_the_block_and_a_follow_up_is_claimed_once() -> None:
    interactions = RecordingFireInteractions()
    outer, inner = (RecordFrame(kind="preset", name="outer"),), (RecordFrame(kind="preset", name="inner"),)
    interactions.record_frames = outer
    with interactions.record_frames_bound(inner):
        assert interactions.current_record_frames() == inner
    assert interactions.current_record_frames() == outer
    assert [await interactions.claim_follow_up(end) for end in ("a", "a", "b")] == [True, False, True]
    assert interactions.follow_ups_claimed == ["a", "b"]


async def test_a_wait_noted_by_a_key_is_read_by_that_key_alone() -> None:
    interactions = RecordingFireInteractions()
    await interactions.note_waited_under("one", for_seconds=60)
    assert interactions.waited_keys == {"one": 60}
    assert [await interactions.waited_under(key) for key in ("one", "other")] == [True, False]


def test_a_delivery_is_authorized_for_the_one_being_made_alone() -> None:
    interactions = RecordingFireInteractions()
    with pytest.raises(PermissionError):
        interactions.assert_delivery_authorized(None)
    interactions.delivering = "a"
    interactions.assert_delivery_authorized("a")
    with pytest.raises(PermissionError):
        interactions.assert_delivery_authorized("b")


async def test_a_templated_text_renders_inline_or_from_its_stored_template() -> None:
    templates = StoredTemplates()
    templates.templates["greeting"] = "hello"
    assert await templates.render_templated_text(TemplatedText(content="inline")) == "inline"
    assert await templates.render_templated_text(TemplatedText(id="greeting")) == "hello"
    with pytest.raises(TemplateNotFoundError):
        await templates.render_templated_text(TemplatedText(id="missing"))


async def test_the_fire_store_answers_its_row_and_records_errors() -> None:
    store = RecordingFireStore(_SCHEDULE)
    with schedule_store_on(store, surface_settings):
        assert schedule_store() is store
        assert (await store.read("nightly")).name == "nightly"
        assert await store.set_fire_outcome("nightly", "refused", read=None) is True
    assert store.fire_errors == [("nightly", "refused")]


def test_the_monitoring_writer_counts_its_flushes_and_shutdowns() -> None:
    monitoring = CountingMonitoring()
    monitoring.active.writer.flush()
    monitoring.active.writer.shutdown()
    monitoring.active.writer.shutdown()
    assert (monitoring.active.writer.flush_calls, monitoring.active.writer.shutdown_calls) == (1, 2)


def test_the_host_loop_runs_on_its_own_thread_and_is_closed_after() -> None:
    async def answer() -> int:
        return 42

    with host_loop_on_thread() as loop:
        assert asyncio.run_coroutine_threadsafe(answer(), loop).result(WAIT_TIMEOUT_S) == 42
    assert loop.is_closed()
