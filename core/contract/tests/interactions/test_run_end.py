"""The end record a driver keeps for a run it parks, and the end it hands back for a run other than the one answered."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.interactions import (
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    RunEndRecord,
    RunFailed,
    SuspendedInteraction,
)
from tai42_contract.presets import PresetOutputStage, PresetParkStages


@pytest.mark.parametrize("nested", [True, False])
def test_a_run_end_record_round_trips_through_json(nested: bool) -> None:
    stages = PresetParkStages(terminal=[PresetOutputStage(preset="p", output_map=".a")])
    record = RunEndRecord(run_delivery_id="rd-1", nested=nested, stages=stages)

    assert RunEndRecord.model_validate_json(record.model_dump_json()) == record
    assert RunEndRecord(run_delivery_id=None, nested=False, stages=PresetParkStages()).run_delivery_id is None


def test_a_run_end_record_that_does_not_say_whether_its_run_is_nested_is_refused() -> None:
    with pytest.raises(ValidationError, match="nested"):
        RunEndRecord.model_validate({"run_delivery_id": "rd-1", "stages": {}})


@pytest.mark.parametrize("result", [None, "text", {"a": [1, None]}])
def test_a_run_end_round_trips_through_json(result: Any) -> None:
    end = RunEnd(run_delivery_id="rd-1", result=result)

    assert RunEnd.model_validate_json(end.model_dump_json()) == end


@pytest.mark.parametrize(
    "result",
    [
        RunFailed(outcome={}),
        SuspendedInteraction(interaction_id="i-1"),
        ResumeBuffered(remaining_ids=["i-1"]),
        ResumeHandedOff(),
    ],
    ids=["failed", "parked", "buffered", "handed off"],
)
def test_a_run_end_is_the_end_of_a_run_that_ended_well(result: Any) -> None:
    with pytest.raises(ValidationError, match="ended well"):
        RunEnd(run_delivery_id="rd-1", result=result)
