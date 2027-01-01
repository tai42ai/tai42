"""The end record of a nested run: a run driven under the continuation of the run that started it.

Its end goes back to that run, or is delivered under an id of its own where nobody waits for it. The record names that
id and keeps, innermost first, the stages of the preset dispatches the starting run made around it. A run that binds a
continuation of its own is nested in none.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    ChainedResume,
    DeliveryAddress,
    RunEndRecord,
    open_nested_run_face,
    reset_chained_resume,
    reset_resume_continuation_tool,
    set_chained_resume,
    set_resume_continuation_tool,
)
from tai42_contract.presets import PresetOutputStage, PresetParkStages
from tai42_contract.tools import RunDelivery, run_delivery, tool_call_frame

from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.interactions.run_end import answering_run
from tai42_skeleton.tools.stage_frames import drive_output_stages, run_stage_scope, stage_frame

from .._fakes.preset_ownership import deployment_presets
from .test_deferred_output_stages import _mapping

KEY = "tai42:chained-park:k"
OF_THE_DOOR = _mapping("{door: .}", "door")
OF_THE_NESTED = _mapping("{nested: .}", "nested")

facet = InteractionsFacet(Mock(spec=TaiMCP))


@pytest.fixture(autouse=True)
def _started_at_a_door() -> Iterator[None]:
    """A run started through a preset at a door, with an id and an address of its own."""
    with (
        tool_call_frame(),
        run_delivery(RunDelivery("rd-p", DeliveryAddress(tool="deliver_tool", context=None))),
        run_stage_scope(),
        stage_frame(OF_THE_DOOR),
    ):
        yield


@contextmanager
def _driver(tool: str = "driver") -> Iterator[None]:
    token = set_resume_continuation_tool(tool)
    try:
        yield
    finally:
        reset_resume_continuation_tool(token)


@contextmanager
def _nested() -> Iterator[None]:
    token = open_nested_run_face()
    try:
        yield
    finally:
        reset_resume_continuation_tool(token)


@contextmanager
def _routed() -> Iterator[None]:
    token = set_chained_resume(ChainedResume(delivery_tool="deliver_chained", chain_key=KEY, asked_by=()))
    try:
        yield
    finally:
        reset_chained_resume(token)


def _assert_nested(record: RunEndRecord, terminal: list[PresetOutputStage]) -> None:
    """``record`` is a nested run's: an id that is neither of the runs around it, and ``terminal`` alone as stages."""
    assert record.nested
    assert record.run_delivery_id not in (None, "", "rd-p", "rd-w")
    assert record.stages == PresetParkStages(terminal=terminal)


def test_a_nested_run_keeps_the_stages_of_the_presets_it_was_started_through_alone() -> None:
    inner = _mapping("{inner: .}", "inner")
    with _driver(), stage_frame(OF_THE_NESTED), stage_frame(inner), _nested(), stage_frame(_mapping(".", "its-own")):
        record = facet.capture_run_end_record()

    _assert_nested(record, [inner, OF_THE_NESTED])


def test_a_nested_run_started_through_no_preset_keeps_no_stage() -> None:
    with _driver(), _nested():
        record = facet.capture_run_end_record()

    _assert_nested(record, [])


def test_each_nested_run_has_an_id_of_its_own() -> None:
    records = []
    with _driver():
        for _run in range(2):
            with _nested():
                records.append(facet.capture_run_end_record())

    assert len({record.run_delivery_id for record in records}) == 2


@pytest.mark.parametrize("innermost_mapped", [True, False])
def test_a_run_nested_in_a_nested_run_keeps_its_own_stages_alone(innermost_mapped: bool) -> None:
    deepest = _mapping("{deepest: .}", "deepest")
    with _driver(), stage_frame(OF_THE_NESTED), _nested():
        if innermost_mapped:
            with stage_frame(deepest), _nested():
                record = facet.capture_run_end_record()
        else:
            with _nested():
                record = facet.capture_run_end_record()

    assert record.stages == PresetParkStages(terminal=[deepest] if innermost_mapped else [])


def test_a_chain_routing_bound_around_the_call_leaves_the_run_nested() -> None:
    with _driver(), stage_frame(OF_THE_NESTED), _nested(), _routed():
        record = facet.capture_run_end_record()

    _assert_nested(record, [OF_THE_NESTED])


def test_a_run_nested_in_a_driven_run_keeps_none_of_the_driven_runs_stages() -> None:
    of_the_drive = PresetParkStages(terminal=[OF_THE_DOOR], chained={KEY: [_mapping("{waiter: .}", "waiter")]})
    waiter = RunEndRecord(run_delivery_id="rd-w", nested=False, stages=of_the_drive)
    with (
        answering_run(),
        drive_output_stages(of_the_drive),
        facet.run_end_record_bound(waiter),
        _driver(),
        stage_frame(OF_THE_NESTED),
        _nested(),
    ):
        record = facet.capture_run_end_record()

    _assert_nested(record, [OF_THE_NESTED])


@pytest.fixture
def resumed() -> RunEndRecord:
    """The record of a run resumed at its own question."""
    return RunEndRecord(
        run_delivery_id="rd-p",
        nested=False,
        stages=PresetParkStages(terminal=[OF_THE_DOOR], chained={KEY: [_mapping("{waiter: .}", "waiter")]}),
    )


@pytest.mark.parametrize("answerer_is_nested", [False, True])
def test_a_resumed_run_is_not_nested_in_the_run_that_answers_it(
    resumed: RunEndRecord, answerer_is_nested: bool
) -> None:
    """The resumed run goes on under the answering run's continuation, in a face opened in that run's."""
    with (
        _driver(),
        stage_frame(_mapping("{answerer: .}", "answerer")),
        _nested() if answerer_is_nested else nullcontext(),
        answering_run(),
        facet.run_end_record_bound(resumed),
        _nested(),
    ):
        record = facet.capture_run_end_record()

    assert record == resumed


@pytest.mark.parametrize("resumed_by_an_answerer", [False, True])
def test_a_run_started_from_inside_a_resumed_run_is_nested_in_it(
    resumed: RunEndRecord, resumed_by_an_answerer: bool
) -> None:
    with (
        _driver(),
        answering_run(),
        facet.run_end_record_bound(resumed),
        _nested() if resumed_by_an_answerer else _driver(),
        stage_frame(OF_THE_NESTED),
        _nested(),
    ):
        record = facet.capture_run_end_record()

    _assert_nested(record, [OF_THE_NESTED])


def test_a_run_with_a_continuation_of_its_own_is_nested_in_none() -> None:
    with _driver(), _nested(), _routed(), stage_frame(OF_THE_NESTED), _driver("called"):
        record = facet.capture_run_end_record()

    assert record == RunEndRecord(
        run_delivery_id="rd-p",
        nested=False,
        stages=PresetParkStages(terminal=[OF_THE_DOOR], chained={KEY: [OF_THE_NESTED]}),
    )


async def test_the_end_of_a_nested_run_settles_by_its_record_once_whoever_drives_it() -> None:
    with _driver(), stage_frame(OF_THE_NESTED), _nested():
        record = facet.capture_run_end_record()
    of_the_question = PresetParkStages(terminal=[OF_THE_DOOR])

    with (
        tai42_app.bound(SimpleNamespace(presets=deployment_presets("nested"))),
        answering_run(),
        drive_output_stages(of_the_question),
        facet.run_end_record_bound(record),
    ):
        with _driver():
            again = facet.capture_run_end_record()
        end = await facet.settle_run_end(3)

    assert end == {"nested": 3}
    assert again == record
