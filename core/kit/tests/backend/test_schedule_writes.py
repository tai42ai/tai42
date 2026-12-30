"""What every schedule write door shares: the name and cadence checks and the stored job kwargs."""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    ScheduleRecord,
    ScheduleRowError,
    UnsupportedScheduleError,
)
from tai42_contract.ownership import RecordOutOfReachError

from tai42_kit.backend import (
    check_cadence_supported,
    check_name_supported,
    error_written_since_read,
    fired_kwargs,
    owned_schedule,
    read_stored_ownership,
)
from tai42_kit.backend.schedule_writes import written_ownership
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from .surface_fakes import OWNERSHIP, FakeStore, SurfaceApp


def test_a_name_the_writer_cannot_hold_is_refused_naming_the_backend_the_name_and_the_reason() -> None:
    refusal = r"^the acme backend cannot hold a schedule named 'my schedule': a name holds no space$"
    with pytest.raises(UnsupportedScheduleError, match=refusal) as exc:
        check_name_supported(FakeStore(refused_name="my schedule"), "my schedule", "acme")
    assert exc.value.status == 400
    assert isinstance(exc.value.__cause__, ValueError)


def test_a_name_the_writer_holds_is_taken() -> None:
    check_name_supported(FakeStore(), "my schedule", "acme")


def test_a_cadence_the_writer_cannot_fire_is_refused_naming_the_backend_and_the_reason() -> None:
    refusal = "the acme backend cannot fire this cadence: relative interval schedules"
    with pytest.raises(UnsupportedScheduleError, match=refusal) as exc:
        check_cadence_supported(FakeStore(), IntervalCadence(every=5, relative=True), "acme")
    assert isinstance(exc.value.__cause__, ValueError)


@pytest.mark.parametrize("cadence", [IntervalCadence(every=5), CrontabCadence()])
def test_a_cadence_the_writer_fires_is_taken(cadence: IntervalCadence | CrontabCadence) -> None:
    check_cadence_supported(FakeStore(), cadence, "acme")


def test_a_relative_cadence_is_taken_by_a_writer_that_fires_it() -> None:
    check_cadence_supported(FakeStore(fires_relative=True), IntervalCadence(every=5, relative=True), "acme")


def test_the_fired_kwargs_carry_the_target_and_the_schedule_s_name_as_the_door_signal() -> None:
    record = ScheduleRecord(
        name="n",
        target_kind="agent",
        target_name="helper",
        args=[],
        kwargs={"x": 1},
        cadence=CrontabCadence(),
        paused=False,
        ownership=OWNERSHIP,
    )
    assert fired_kwargs(record, "backend_tool_name") == {
        "x": 1,
        SCHEDULE_DOOR_ARG: "n",
        SCHEDULE_TARGET_KIND_ARG: "agent",
        "backend_tool_name": "helper",
    }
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


async def test_a_write_over_another_s_stored_name_is_refused_and_a_new_name_is_the_decided_owner_s() -> None:
    store = FakeStore()
    store.seed("bobs", ownership=OWNERSHIP.model_copy(update={"owner": "bob"}))
    with tai42_app.bound(SurfaceApp()):
        with pytest.raises(RecordOutOfReachError):
            async with written_ownership(store, "bobs"):
                pass
        async with written_ownership(store, "new") as ownership:
            assert ownership == OWNERSHIP


def _error(message: str, day: int | None = None) -> ScheduleRowError:
    return ScheduleRowError(message=message, at_iso=None if day is None else f"2026-01-0{day}T00:00:00+00:00")


@pytest.mark.parametrize(
    ("found", "read", "written"),
    [
        pytest.param(None, None, False, id="none-over-none"),
        pytest.param(None, _error("read", 2), False, id="cleared"),
        pytest.param(_error("read", 2), _error("read", 2), False, id="as-read"),
        pytest.param(_error("read"), _error("read"), False, id="as-read-without-stamps"),
        pytest.param(_error("found", 1), None, True, id="none-read"),
        pytest.param(_error("found"), _error("read", 2), True, id="found-without-stamp"),
        pytest.param(_error("found", 1), _error("read"), True, id="read-without-stamp"),
        pytest.param(_error("found", 1), _error("read", 2), False, id="older"),
        pytest.param(_error("found", 2), _error("read", 2), True, id="same-moment"),
        pytest.param(_error("found", 3), _error("read", 2), True, id="newer"),
    ],
)
def test_an_error_was_written_since_the_read_where_it_is_another_one_not_stamped_before_it(
    found: ScheduleRowError | None, read: ScheduleRowError | None, written: bool
) -> None:
    assert error_written_since_read(found, read) is written
