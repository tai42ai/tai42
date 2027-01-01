"""The celery worker fires every dequeued job through the kit ``backend_fire`` seam.

A schedule's job binds its ``runs_as`` pair and drives the schedule door; a background task's job is
the ``continuation`` door's run, bound to its submitter's pair and driven under the state context it
carries; a task's job carrying no context runs the tool directly, with no deposit."""

from __future__ import annotations

import pytest
from celery.backends.cache import CacheBackend
from tai42_contract.backend import IntervalCadence, ScheduleRowError, StoredSchedule
from tai42_kit.backend.testing import RecordingFireStore, schedule_store_on
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_RETRY_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_SUBJECT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_backend_celery.core.settings import celery_settings
from tai42_backend_celery.core.tasks import run_tool, tool_execution

from ._beat_clock import SCHEDULE_OWNERSHIP

_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}
_CONTEXT = {
    "door": "api",
    "candidates": {"target_kind": "tool", "target_name": "assistant", "by_kind": {"person": "p-1"}},
    "thread": "th-1",
    "actor": "alice",
}


async def test_scheduled_fire_with_key_and_contract_drives_the_door(stub_app, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingFireStore(
        StoredSchedule(
            name="nightly",
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
            error=ScheduleRowError(message="an earlier refusal"),
        )
    )
    stub_app.tools.run_result = "ok"
    arg = celery_settings().tool_name_arg
    with schedule_store_on(store, celery_settings):
        await run_tool(
            "task-1",
            **{
                arg: "greet",
                SCHEDULE_DOOR_ARG: "nightly",
                SCHEDULE_TARGET_KIND_ARG: "tool",
                SCHEDULE_RETRY_ARG: "never_reached",
                SCHEDULE_SUBJECT_ARG: _SUBJECT,
                SCHEDULE_RUNS_AS_ARG: "svc",
                SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
                SCHEDULE_CONTRACT_ARG: {"start_expr": {"content": "{greeting: .m}"}},
                "m": "hi",
            },
        )
    # The stamped identity is bound and the door is driven receiver-less; the contract's ``start_expr``
    # replaces the base arguments, and the tool runs under the ``schedule`` subject context.
    assert stub_app.interactions.binds == [("schedule", "svc", "fp-1")]
    # The fire worked, so it clears the error the row held.
    assert store.fire_errors == [("nightly", None)]
    assert stub_app.interactions.visit_calls[0].receives_outcome is False
    assert stub_app.interactions.visit_calls[0].context.door == "schedule"
    assert stub_app.interactions.visit_calls[0].context.candidates.by_kind == {"person": "p-1"}
    assert stub_app.tools.run_calls == [("greet", {"greeting": "hi"})]


async def test_scheduled_fire_whose_tool_fails_records_it_on_the_schedule_s_row(
    stub_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RecordingFireStore(
        StoredSchedule(
            name="nightly",
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
            error=ScheduleRowError(message="an earlier refusal"),
        )
    )
    monkeypatch.setattr(stub_app.tools, "run_error", RuntimeError("the tool is down"))
    with schedule_store_on(store, celery_settings), pytest.raises(RuntimeError, match="the tool is down"):
        await run_tool(
            "task-1",
            **{
                celery_settings().tool_name_arg: "greet",
                SCHEDULE_DOOR_ARG: "nightly",
                SCHEDULE_TARGET_KIND_ARG: "tool",
                SCHEDULE_RETRY_ARG: "never_reached",
                SCHEDULE_RUNS_AS_ARG: "svc",
                SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
            },
        )
    ((name, error),) = store.fire_errors
    assert (name, error.message) == ("nightly", "the tool is down")


async def test_task_job_runs_as_the_continuation_door_on_its_carried_context(stub_app) -> None:
    stub_app.tools.run_result = "ok"
    arg = celery_settings().tool_name_arg
    await run_tool(
        "task-1",
        **{
            arg: "greet",
            FORWARDED_STATE_CONTEXT_ARG: _CONTEXT,
            SCHEDULE_RUNS_AS_ARG: "svc",
            SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
            "message": "hi",
        },
    )
    # The submitter's pair binds as the ``continuation`` door and the run is driven receiver-less under the
    # carried context, its door ``continuation``: the base arguments start unchanged.
    assert stub_app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert stub_app.interactions.visit_calls[0].receives_outcome is False
    assert stub_app.interactions.visit_calls[0].context.door == "continuation"
    assert stub_app.tools.run_calls == [("greet", {"message": "hi"})]


async def test_plain_background_job_runs_the_tool_directly(stub_app) -> None:
    stub_app.tools.run_result = "ok"
    arg = celery_settings().tool_name_arg
    # A top-level ``subject`` argument is an ordinary tool argument; a job carrying no context is bound as
    # the ``continuation`` door and runs as a plain ``run_tool``, with no deposit and no door drive.
    await run_tool("task-1", **{arg: "greet", "subject": _SUBJECT, "message": "hi"})
    assert stub_app.interactions.visit_calls == []
    assert stub_app.interactions.binds == [("continuation", None, None)]
    assert stub_app.tools.run_calls == [("greet", {"subject": _SUBJECT, "message": "hi"})]


def test_a_scheduled_fire_at_an_agent_hands_its_input_over_under_the_celery_task_s_id(
    stub_app, result_backend: CacheBackend
) -> None:
    store = RecordingFireStore(
        StoredSchedule(name="nightly", cadence=IntervalCadence(every=60), paused=False, ownership=SCHEDULE_OWNERSHIP)
    )
    stub_app.interactions.handed_over.clear()
    kwargs = {
        celery_settings().tool_name_arg: "helper",
        SCHEDULE_DOOR_ARG: "nightly",
        SCHEDULE_TARGET_KIND_ARG: "agent",
        SCHEDULE_INPUT_ARG: {"text": "the nightly digest", "attachments": []},
        SCHEDULE_RUNS_AS_ARG: "svc",
        SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
    }
    try:
        with schedule_store_on(store, celery_settings):
            tool_execution.apply(kwargs=kwargs, task_id="task-1").get()
    finally:
        tool_execution.close_loop()  # close the task loop opened by apply()
    ((fire, _),) = stub_app.interactions.handed_over
    assert fire.input_id == "task-1"
