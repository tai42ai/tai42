"""What every schedule write door shares: the cadence check and the stored job kwargs."""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord
from tai42_contract.ownership import RecordOutOfReachError

from tai42_kit.backend import check_cadence_supported, fired_kwargs, owned_schedule, read_stored_ownership
from tai42_kit.backend.schedule_writes import written_ownership
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from .surface_fakes import OWNERSHIP, FakeStore, SurfaceApp


def test_a_writer_without_relative_intervals_refuses_a_relative_cadence() -> None:
    writer = FakeStore(relative_intervals=False)
    with pytest.raises(ValueError, match="the acme backend does not support relative interval schedules"):
        check_cadence_supported(writer, IntervalCadence(every=5, relative=True), "acme")


@pytest.mark.parametrize("cadence", [IntervalCadence(every=5), CrontabCadence()])
def test_a_writer_without_relative_intervals_takes_every_other_cadence(
    cadence: IntervalCadence | CrontabCadence,
) -> None:
    check_cadence_supported(FakeStore(relative_intervals=False), cadence, "acme")


def test_a_writer_with_relative_intervals_takes_a_relative_cadence() -> None:
    writer = FakeStore(relative_intervals=True)
    check_cadence_supported(writer, IntervalCadence(every=5, relative=True), "acme")


def test_the_fired_kwargs_carry_the_tool_and_the_schedule_s_name_as_the_door_signal() -> None:
    record = ScheduleRecord(
        name="n", tool="t", args=[], kwargs={"x": 1}, cadence=CrontabCadence(), paused=False, ownership=OWNERSHIP
    )
    assert fired_kwargs(record, "backend_tool_name") == {"x": 1, SCHEDULE_DOOR_ARG: "n", "backend_tool_name": "t"}
    assert record.kwargs == {"x": 1}


def test_the_stored_ownership_reads_back_and_its_absence_or_malformation_raises() -> None:
    assert read_stored_ownership("n", OWNERSHIP.model_dump_json(), "hash n") == OWNERSHIP
    with pytest.raises(ValueError, match=r"^schedule 'n' at hash n holds no ownership fields$"):
        read_stored_ownership("n", None, "hash n")
    with pytest.raises(ValueError, match="schedule 'n' at hash n holds malformed ownership fields"):
        read_stored_ownership("n", '{"owner": "alice"}', "hash n")


def test_the_owned_schedule_joins_the_stored_ownership_and_the_kwargs_key_pair() -> None:
    seeded = FakeStore().seed("n")
    stored = seeded.model_copy(
        update={"kwargs": {**seeded.kwargs, SCHEDULE_RUNS_AS_ARG: "k1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"}}
    )
    record = owned_schedule(stored)
    assert (record.owner, record.runs_as, record.runs_as_fingerprint) == ("alice", "k1", "fp-1")
    assert record.stored_ownership() == OWNERSHIP


async def test_a_write_over_another_s_stored_name_is_refused_and_a_new_name_takes_the_stamp() -> None:
    store = FakeStore()
    store.seed("bobs", ownership=OWNERSHIP.model_copy(update={"owner": "bob"}))
    with tai42_app.bound(SurfaceApp()):
        with pytest.raises(RecordOutOfReachError):
            async with written_ownership(store, "bobs", OWNERSHIP.model_dump(mode="json")):
                pass
        async with written_ownership(store, "new", OWNERSHIP.model_dump(mode="json")) as ownership:
            assert ownership == OWNERSHIP
