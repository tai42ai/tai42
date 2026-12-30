"""The arq worker fires every dequeued job through the kit ``backend_fire`` seam.

A schedule's job binds its ``runs_as`` pair and drives the schedule door; a background task's job is
the ``continuation`` door's run, bound to its submitter's pair and driven under the state context it
carries; a task's job carrying no context runs the tool directly, with no deposit."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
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

from tai42_backend_arq import tasks
from tai42_backend_arq.settings import arq_settings

from .conftest import SCHEDULE_OWNERSHIP

_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}
_CONTEXT = {
    "door": "api",
    "candidates": {"target_kind": "tool", "target_name": "assistant", "by_kind": {"person": "p-1"}},
    "thread": "th-1",
    "actor": "alice",
}
_CTX: dict[str, Any] = {"redis": None, "job_id": "job-1", tasks.JOB_TIMEOUT_KEY: 300}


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
    stub_app.tools.reply = AsyncMock(return_value="ok")
    arg = arq_settings().tool_name_arg
    with schedule_store_on(store, arq_settings):
        await tasks.tool_execution(
            _CTX,
            {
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
    stub_app.tools.reply.assert_awaited_once_with("greet", {"greeting": "hi"})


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
    monkeypatch.setattr(stub_app.tools, "reply", AsyncMock(side_effect=RuntimeError("the tool is down")))
    with schedule_store_on(store, arq_settings), pytest.raises(RuntimeError, match="the tool is down"):
        await tasks.tool_execution(
            _CTX,
            {
                arq_settings().tool_name_arg: "greet",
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
    stub_app.tools.reply = AsyncMock(return_value="ok")
    arg = arq_settings().tool_name_arg
    await tasks.tool_execution(
        _CTX,
        {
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
    stub_app.tools.reply.assert_awaited_once_with("greet", {"message": "hi"})


async def test_plain_background_job_runs_the_tool_directly(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value="ok")
    arg = arq_settings().tool_name_arg
    # A top-level ``subject`` argument is an ordinary tool argument; a job carrying no context is bound as
    # the ``continuation`` door and runs as a plain ``run_tool``, with no deposit and no door drive.
    await tasks.tool_execution(_CTX, {arg: "greet", "subject": _SUBJECT, "message": "hi"})
    assert stub_app.interactions.visit_calls == []
    assert stub_app.interactions.binds == [("continuation", None, None)]
    stub_app.tools.reply.assert_awaited_once_with("greet", {"subject": _SUBJECT, "message": "hi"})


async def test_a_scheduled_fire_at_an_agent_hands_its_input_over_under_the_arq_job_s_id(stub_app) -> None:
    store = RecordingFireStore(
        StoredSchedule(name="nightly", cadence=IntervalCadence(every=60), paused=False, ownership=SCHEDULE_OWNERSHIP)
    )
    stub_app.interactions.handed_over.clear()
    with schedule_store_on(store, arq_settings):
        await tasks.tool_execution(
            _CTX,
            {
                arq_settings().tool_name_arg: "helper",
                SCHEDULE_DOOR_ARG: "nightly",
                SCHEDULE_TARGET_KIND_ARG: "agent",
                SCHEDULE_INPUT_ARG: {"text": "the nightly digest", "attachments": []},
                SCHEDULE_RUNS_AS_ARG: "svc",
                SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
            },
        )
    ((fire, _),) = stub_app.interactions.handed_over
    assert fire.input_id == _CTX["job_id"]
