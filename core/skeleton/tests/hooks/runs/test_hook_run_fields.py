"""A hook-run job's stored fields."""

from __future__ import annotations

import dataclasses
import json

import pytest
from tests._deep_json import deepest_json_array

from tai42_skeleton.hooks.runs.models import HookRun, OwnedRecordName
from tai42_skeleton.utils.finite_json import NonFiniteNumberError, UnstorableJsonError


def _job(payload: dict[str, object]) -> HookRun:
    return HookRun(
        id="job-1",
        topic="events.alert",
        hook="relay",
        payload=payload,
        status="pending",
        attempts=0,
        next_attempt_at=0.0,
        created_at=0.0,
        door="hook",
    )


def test_a_job_payload_is_stored_as_json() -> None:
    assert _job({"level": 2.5}).to_fields()["payload"] == '{"level": 2.5}'


def test_a_job_payload_holding_a_non_finite_float_is_refused() -> None:
    refused = r"^the payload of hook job 'job-1' holds a number JSON cannot carry"
    with pytest.raises(NonFiniteNumberError, match=refused):
        _job({"level": float("nan")}).to_fields()


def test_a_job_payload_too_deep_to_be_read_back_is_refused() -> None:
    payload = {"body": json.loads(deepest_json_array())}
    refused = r"^the payload of hook job 'job-1' cannot be stored and read back: "
    with pytest.raises(UnstorableJsonError, match=refused):
        _job(payload).to_fields()


def test_the_record_a_job_is_about_is_read_back() -> None:
    about = OwnedRecordName(kind="widgets", name="w1")
    fields = dataclasses.replace(_job({}), about=about).to_fields()
    assert HookRun.from_fields(fields).about == about


def test_a_job_about_no_record_stores_none() -> None:
    fields = _job({}).to_fields()
    assert "about" not in fields
    assert HookRun.from_fields(fields).about is None
