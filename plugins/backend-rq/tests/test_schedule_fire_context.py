"""The rq worker fires every dequeued job through the kit ``backend_fire`` seam.

A schedule's job binds its ``runs_as`` pair and drives the schedule door; a background task's job is
the ``continuation`` door's run, bound to its submitter's pair and driven under the state context it
carries; a task's job carrying no context runs the tool directly, with no deposit."""

from __future__ import annotations

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleRowError, StoredSchedule
from tai42_kit.backend.testing import RecordingFireStore, schedule_store_on
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RETRY_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_SUBJECT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_backend_rq.settings import rq_settings

from .conftest import SCHEDULE_OWNERSHIP, perform_tool_job

_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}
_CONTEXT = {
    "door": "api",
    "candidates": {"target_kind": "tool", "target_name": "assistant", "by_kind": {"person": "p-1"}},
    "thread": "th-1",
    "actor": "alice",
}


def test_scheduled_fire_with_key_and_contract_drives_the_door(app, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingFireStore(
        StoredSchedule(
            name="nightly",
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
            error=ScheduleRowError(message="an earlier refusal"),
        )
    )
    app.tools.run_result = "ok"
    arg = rq_settings().tool_name_arg
    with schedule_store_on(store, rq_settings):
        perform_tool_job(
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
            }
        )
    # The stamped identity is bound and the door is driven receiver-less; the contract's ``start_expr``
    # replaces the base arguments, and the tool runs under the ``schedule`` subject context.
    assert app.interactions.binds == [("schedule", "svc", "fp-1")]
    # The fire worked, so it clears the error the row held.
    assert store.fire_errors == [("nightly", None)]
    assert app.interactions.visit_calls[0].receives_outcome is False
    assert app.interactions.visit_calls[0].context.door == "schedule"
    assert app.interactions.visit_calls[0].context.candidates.by_kind == {"person": "p-1"}
    assert app.tools.run_calls == [("greet", {"greeting": "hi"})]


def test_scheduled_fire_whose_tool_fails_records_it_on_the_schedule_s_row(app, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingFireStore(
        StoredSchedule(
            name="nightly",
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
            error=ScheduleRowError(message="an earlier refusal"),
        )
    )
    monkeypatch.setattr(app.tools, "run_error", RuntimeError("the tool is down"))
    with schedule_store_on(store, rq_settings), pytest.raises(RuntimeError, match="the tool is down"):
        perform_tool_job(
            **{
                rq_settings().tool_name_arg: "greet",
                SCHEDULE_DOOR_ARG: "nightly",
                SCHEDULE_TARGET_KIND_ARG: "tool",
                SCHEDULE_RETRY_ARG: "never_reached",
                SCHEDULE_RUNS_AS_ARG: "svc",
                SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
            },
        )
    ((name, error),) = store.fire_errors
    assert (name, error.message) == ("nightly", "the tool is down")


def test_task_job_runs_as_the_continuation_door_on_its_carried_context(app) -> None:
    app.tools.run_result = "ok"
    arg = rq_settings().tool_name_arg
    perform_tool_job(
        **{
            arg: "greet",
            FORWARDED_STATE_CONTEXT_ARG: _CONTEXT,
            SCHEDULE_RUNS_AS_ARG: "svc",
            SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
            "message": "hi",
        }
    )
    # The submitter's pair binds as the ``continuation`` door and the run is driven receiver-less under the
    # carried context, its door ``continuation``: the base arguments start unchanged.
    assert app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert app.interactions.visit_calls[0].receives_outcome is False
    assert app.interactions.visit_calls[0].context.door == "continuation"
    assert app.tools.run_calls == [("greet", {"message": "hi"})]


def test_plain_background_job_runs_the_tool_directly(app) -> None:
    app.tools.run_result = "ok"
    arg = rq_settings().tool_name_arg
    # A top-level ``subject`` argument is an ordinary tool argument; a job carrying no context is bound as
    # the ``continuation`` door and runs as a plain ``run_tool``, with no deposit and no door drive.
    perform_tool_job(**{arg: "greet", "subject": _SUBJECT, "message": "hi"})
    assert app.interactions.visit_calls == []
    assert app.interactions.binds == [("continuation", None, None)]
    assert app.tools.run_calls == [("greet", {"subject": _SUBJECT, "message": "hi"})]
