"""A step of a park's end: before the bound its raise propagates; at the bound it is logged and the end goes on."""

from __future__ import annotations

import logging

import pytest
from tai42_kit.interactions.park_index import DriveInProgressError

from tai42_skeleton.interactions.bound_raise import log_raise_and_go_on_at_bound

_log = logging.getLogger("bound-raise-test")


def test_before_the_bound_a_raise_propagates() -> None:
    with pytest.raises(RuntimeError, match="step failed"), log_raise_and_go_on_at_bound(False, _log, "closing %s", "p"):
        raise RuntimeError("step failed")


def test_at_the_bound_a_raise_is_logged_and_the_sequence_goes_on(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    went_on = False
    with log_raise_and_go_on_at_bound(True, _log, "closing %s: its step failed", "p-1"):
        raise RuntimeError("step failed")
    went_on = True

    assert went_on
    (record,) = caplog.records
    assert record.getMessage() == "closing p-1: its step failed"
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "step failed"


@pytest.mark.parametrize("at_bound", [False, True], ids=["completion", "bound"])
def test_a_live_drive_propagates_at_both(at_bound: bool, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    with pytest.raises(DriveInProgressError), log_raise_and_go_on_at_bound(at_bound, _log, "closing %s", "p"):
        raise DriveInProgressError("thread-1", "p")
    assert caplog.records == []


def test_a_step_that_ends_well_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    with log_raise_and_go_on_at_bound(True, _log, "closing %s", "p"):
        pass
    assert caplog.records == []
