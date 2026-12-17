"""The Celery schedule store: a record saved as the RedBeat entry of its name."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
from celery import Celery
from celery.schedules import crontab, schedule
from redbeat import RedBeatSchedulerEntry
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG, SCHEDULE_TARGET_KIND_ARG

from tai42_backend_celery.core import schedule_store
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.settings import celery_settings

from .conftest import SCHEDULE_OWNERSHIP, SCHEDULE_OWNERSHIP_JSON, FakeRedis


class _FakeEntry:
    instances: ClassVar[list[_FakeEntry]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.saved = False
        type(self).instances.append(self)

    def save(self) -> None:
        self.saved = True


@pytest.fixture
def fake_entry(monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis) -> type[_FakeEntry]:
    _FakeEntry.instances = []
    monkeypatch.setattr(schedule_store, "RedBeatSchedulerEntry", _FakeEntry)
    return _FakeEntry


def _record(cadence: Any, *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name="nightly",
        target_kind="tool",
        target_name="sample_tool",
        args=[1],
        kwargs={"b": "x"},
        cadence=cadence,
        paused=paused,
        ownership=SCHEDULE_OWNERSHIP,
    )


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("61 * * * *", "Invalid end range"),
        ("-1 * * * *", "negative numbers not supported"),
        ("0 0 31 2 *", "unable to rollover"),
    ],
    ids=["invalid", "unparsable", "matches-no-time"],
)
def test_the_store_refuses_a_crontab_beat_cannot_fire(expression: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        CeleryScheduleStore().check_cadence(CrontabCadence.model_validate({"expression": expression}))


@pytest.mark.parametrize(
    "cadence",
    [
        IntervalCadence(every=30),
        IntervalCadence(every=30, relative=True),
        CrontabCadence.model_validate({"expression": "0 9 * * 1"}),
    ],
    ids=["interval", "relative", "crontab"],
)
def test_the_store_takes_a_cadence_beat_fires(cadence: IntervalCadence | CrontabCadence) -> None:
    CeleryScheduleStore().check_cadence(cadence)


async def test_write_saves_an_interval_entry_naming_the_tool(fake_entry: type[_FakeEntry]) -> None:
    await CeleryScheduleStore().write(_record(IntervalCadence(every=30)))

    (entry,) = fake_entry.instances
    assert entry.saved
    assert entry.kwargs["name"] == "nightly"
    assert entry.kwargs["task"] == "celery.tool_execution"
    assert isinstance(entry.kwargs["schedule"], schedule)
    assert entry.kwargs["schedule"].run_every.total_seconds() == 30.0
    assert entry.kwargs["args"] == [1]
    assert entry.kwargs["kwargs"] == {
        "b": "x",
        SCHEDULE_DOOR_ARG: "nightly",
        SCHEDULE_TARGET_KIND_ARG: "tool",
        "backend_tool_name": "sample_tool",
    }
    assert entry.kwargs["enabled"] is True


async def test_write_stores_the_ownership_beside_the_entry_and_set_ownership_rewrites_it_alone(
    fake_entry: type[_FakeEntry], fake_redis: FakeRedis
) -> None:
    store = CeleryScheduleStore()
    await store.write(_record(IntervalCadence(every=30)))
    key = celery_settings().redbeat_task_key("nightly")
    assert fake_redis.hashes[key]["ownership"] == SCHEDULE_OWNERSHIP_JSON
    assert await store.set_ownership("nightly", SCHEDULE_OWNERSHIP) is False
    fake_redis.hashes[key]["definition"] = "{}"
    shared = SCHEDULE_OWNERSHIP.model_copy(update={"visibility": "shared", "shared_with": "*"})
    assert await store.set_ownership("nightly", shared) is True
    assert fake_redis.hashes[key] == {"ownership": shared.model_dump_json(), "definition": "{}"}


async def test_write_saves_a_crontab_entry(fake_entry: type[_FakeEntry]) -> None:
    await CeleryScheduleStore().write(_record(CrontabCadence(minute="0", hour="9", day_of_week="1")))

    (entry,) = fake_entry.instances
    assert isinstance(entry.kwargs["schedule"], crontab)
    assert entry.kwargs["schedule"]._orig_day_of_week == "1"


async def test_write_keeps_a_relative_interval(fake_entry: type[_FakeEntry]) -> None:
    await CeleryScheduleStore().write(_record(IntervalCadence(every=30, relative=True)))

    (entry,) = fake_entry.instances
    assert entry.kwargs["schedule"].relative is True


async def test_write_saves_a_paused_record_as_a_redbeat_disabled_entry(fake_entry: type[_FakeEntry]) -> None:
    await CeleryScheduleStore().write(_record(IntervalCadence(every=30), paused=True))

    (entry,) = fake_entry.instances
    assert entry.kwargs["enabled"] is False


@pytest.mark.parametrize(("paused", "due"), [(True, False), (False, True)])
async def test_beat_fires_an_overdue_entry_only_when_its_record_is_not_paused(
    fake_entry: type[_FakeEntry], paused: bool, due: bool
) -> None:
    await CeleryScheduleStore().write(_record(IntervalCadence(every=30), paused=paused))

    (written,) = fake_entry.instances
    # The entry is never saved or loaded: RedBeat only reads the URL from the app's config.
    probe_app = Celery("paused-probe", config_source={"redbeat_redis_url": "redis://redbeat.invalid/0"})
    entry = RedBeatSchedulerEntry(**{**written.kwargs, "app": probe_app}, last_run_at=datetime(2000, 1, 1, tzinfo=UTC))
    assert entry.is_due()[0] is due
