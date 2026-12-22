"""A hook-run job's stored fields."""

from __future__ import annotations

import pytest

from tai42_skeleton.hooks.runs.models import HookRun
from tai42_skeleton.utils.finite_json import NonFiniteNumberError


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
