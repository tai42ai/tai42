"""The schedule door of the platform state store — a scheduled fire carrying a top-level
``subject`` door field writes the subject's record under the platform-stamped ``schedule``
door, and a malformed subject is refused when the schedule is created.

A schedule fire is anonymous/system: the worker sees only the job kwargs, so "this is a
schedule, keyed on this subject" is stamped at creation (the create door, from the top-level
``subject`` field) and re-established at the fire (the worker's ``schedule`` state context).
Over ``schedule_stack`` (the scheduling home, backend + scheduler process, access control OFF):

- a schedule created with a well-formed top-level ``subject`` fires ``state_merge``, which
  resolves the subject from the ambient ``schedule`` context, and the record lands under that
  subject with the ledger recording the ``schedule`` door and a null actor (a system fire has
  no accountable principal);
- a schedule whose ``subject`` is malformed is refused at ``POST /api/schedules`` — a job
  that could never resolve its subject is never persisted.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state, record_path, record_writes, wait_record

pytestmark = pytest.mark.needs(
    "kind:backend",
    "kind:states",
    "setting:extension:schedule_task",
)

# A whole-second interval — the rq scheduler re-arms on integer seconds, so a fractional
# period cannot be represented there (mirrors the schedule_task leg).
_INTERVAL_SECONDS = 2

_SUBJECT = {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}
_LAST = {"last": {"type": "string"}}


@pytest.mark.needs("setting:backend-scheduler-process")
async def test_scheduled_job_with_subject_writes_record_via_the_schedule_door(
    schedule_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = schedule_stack.api(port=schedule_stack.port_a)
    state = uniq("jobstatus")
    await declare_state(api, state, _SUBJECT["kind"], _LAST)

    schedule_name = uniq("schedule")
    marker = uniq("tick")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": "state_merge",
            "tool_kwargs": {"state": state, "patch": {"last": marker}},
            "subject": _SUBJECT,
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": schedule_name,
        },
    )
    path = record_path(state, _SUBJECT)
    try:
        record = await wait_record(
            api, path, lambda written: written is not None, f"the scheduled fire never wrote the record for {state!r}"
        )
        assert record["data"]["last"] == marker
        assert record["subject"] == _SUBJECT

        writes = await record_writes(api, path)
        assert writes, "the scheduled write left no ledger row"
        origin = writes[0]["origin"]
        assert origin["door"] == "schedule"
        # A schedule fire is anonymous/system — no accountable principal.
        assert origin["actor"] is None, origin
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")


async def test_malformed_schedule_subject_is_refused_at_create(
    schedule_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = schedule_stack.api(port=schedule_stack.port_a)
    state = uniq("jobstatus")
    await declare_state(api, state, _SUBJECT["kind"], _LAST)

    # A partial subject (no target) can never resolve — refused at create by the model, never persisted.
    resp = await api.request_raw(
        "POST",
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": "state_merge",
            "tool_kwargs": {"state": state, "patch": {"last": "x"}},
            "subject": {"kind": "job", "key": "j1"},
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": uniq("bad"),
        },
    )
    assert resp.status_code == 400, resp.text
    assert "subject" in resp.json()["error"].lower(), resp.text
