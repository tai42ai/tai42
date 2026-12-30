"""What a job's end carries across a queue: the name of a typed end, and the data of a failed one."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel
from tai42_contract.interactions import (
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
)

from tai42_kit.backend.job_end import revived_end, revived_failure, stored_failure, typed_end_name


@pytest.mark.parametrize(
    "end",
    [
        SuspendedInteraction(interaction_id="i-1"),
        ResumeBuffered(remaining_ids=["i-2"]),
        ResumeHandedOff(),
        RunEnd(run_delivery_id="run-1", result={"answer": 42}),
    ],
)
def test_a_typed_end_is_revived_from_its_name_and_its_data(end: BaseModel) -> None:
    name = typed_end_name(end)
    assert name is not None
    assert revived_end(name, end.model_dump(mode="json")) == end


@pytest.mark.parametrize("value", [None, "RunEnd", {"remaining_ids": []}, RunFailed(outcome={})])
def test_any_other_value_is_plain_data(value: Any) -> None:
    assert typed_end_name(value) is None


def test_a_failure_is_revived_from_the_json_it_is_stored_as() -> None:
    failure = RunTerminalFailed({"code": 7}, reply="Try again tomorrow.", run_delivery_id="run-1")

    revived = revived_failure(json.loads(json.dumps(stored_failure(failure))))

    assert (revived.outcome, revived.reply, revived.run_delivery_id) == ({"code": 7}, "Try again tomorrow.", "run-1")
