"""The Celery schedule store: a record saved as the RedBeat entry of its name."""

from __future__ import annotations

import json
from typing import Any

import pytest
from redbeat import RedBeatSchedulerEntry
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord, ScheduleRowError
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG, SCHEDULE_TARGET_KIND_ARG

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.redbeat_mapping import to_celery_schedule
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

from ._beat_clock import HOUR, HOURLY, Beat, record
from .conftest import SCHEDULE_OWNERSHIP, SCHEDULE_OWNERSHIP_JSON, FakeRedis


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


async def test_write_stores_the_entry_redbeat_s_own_save_stores(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat
) -> None:
    client = stub_app.clients.client
    for cadence in (
        IntervalCadence(every=30),
        IntervalCadence(every=30, relative=True),
        CrontabCadence(minute="0", hour="9", day_of_week="1"),
    ):
        for paused in (False, True):
            await store.write(_record(cadence, paused=paused))
            written = json.loads(await client.hget("redbeat:nightly", "definition"))
            assert written["kwargs"] == {
                "b": "x",
                SCHEDULE_DOOR_ARG: "nightly",
                SCHEDULE_TARGET_KIND_ARG: "tool",
                "backend_tool_name": "sample_tool",
            }
            await client.delete("redbeat:nightly")

            RedBeatSchedulerEntry(
                name="nightly",
                task="celery.tool_execution",
                schedule=to_celery_schedule(cadence),
                args=[1],
                kwargs=written["kwargs"],
                enabled=not paused,
                app=celery_app,
            ).save()

            assert written == json.loads(await client.hget("redbeat:nightly", "definition"))


async def test_write_stores_the_ownership_beside_the_entry_and_set_ownership_rewrites_it_alone(
    fake_redis: FakeRedis,
) -> None:
    store = CeleryScheduleStore()
    await store.write(_record(IntervalCadence(every=30)))
    entry = fake_redis.hashes["redbeat:nightly"]
    assert entry["ownership"] == SCHEDULE_OWNERSHIP_JSON
    kept = {field: value for field, value in entry.items() if field != "ownership"}
    shared = SCHEDULE_OWNERSHIP.model_copy(update={"visibility": "shared", "shared_with": "*"})
    assert await store.set_ownership("nightly", shared) is True
    assert fake_redis.hashes == {"redbeat:nightly": {**kept, "ownership": shared.model_dump_json()}}


async def test_a_hash_without_a_definition_is_no_schedule(fake_redis: FakeRedis) -> None:
    store = CeleryScheduleStore()
    refusal = ScheduleRowError(message="refused", at_iso="2026-02-01T00:00:00+00:00")
    stray = {"redbeat:nightly": {"fire_error": refusal.model_dump_json()}}
    fake_redis.hashes = {key: dict(fields) for key, fields in stray.items()}
    assert await store.exists("nightly") is False
    assert await store.set_ownership("nightly", SCHEDULE_OWNERSHIP) is False
    assert await store.set_fire_error("nightly", None) is False
    assert fake_redis.hashes == stray
    assert await store.delete("nightly") is False


# --- names -------------------------------------------------------------------


@pytest.mark.parametrize("name", [":lock", ":statics", ":schedule"])
def test_the_store_refuses_a_name_of_redbeat_s_own_keys(name: str) -> None:
    with pytest.raises(ValueError, match="a name starting with ':' is one of RedBeat's own keys"):
        CeleryScheduleStore().check_name(name)


async def test_a_name_starting_with_redbeat_s_prefix_is_an_ordinary_name(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    store.check_name("redbeat:x")
    await store.write(record("redbeat:x", HOURLY))
    await store.write(record("x", HOURLY))
    assert [row.name for row in await store.read_all()] == ["redbeat:x", "x"]
    assert await store.delete("redbeat:x") is True
    assert [row.name for row in await store.read_all()] == ["x"]
    assert await store.exists("redbeat:x") is False


@pytest.mark.parametrize("name", ["celery.backend_cleanup", "configured"])
def test_the_store_refuses_the_name_of_an_entry_the_beat_keeps(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setitem(celery_app.conf.beat_schedule, "configured", {"task": "some.task", "schedule": HOUR})
    with pytest.raises(ValueError, match="the beat keeps an entry of its own under this name"):
        CeleryScheduleStore().check_name(name)


async def test_an_entry_the_beat_keeps_for_itself_is_no_schedule_and_still_fires(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(celery_app.backend), "supports_autoexpire", False)
    sent: list[str] = []
    monkeypatch.setattr(celery_app, "send_task", lambda task, *args, **options: sent.append(task))
    await store.write(record("job", HOURLY))

    beat.set_up()

    assert [row.name for row in await store.read_all()] == ["job"]
    assert await store.read("celery.backend_cleanup") is None
    assert await store.exists("celery.backend_cleanup") is False
    await beat.run(24 * HOUR)
    assert sent == ["celery.backend_cleanup"]


@pytest.mark.parametrize("stored_before", [False, True], ids=["new", "over-a-schedule"])
async def test_a_beat_schedule_entry_that_fires_the_tool_task_is_no_schedule(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch, stored_before: bool
) -> None:
    await store.write(record("job", HOURLY))
    if stored_before:
        await store.write(record("configured", HOURLY))
    monkeypatch.setitem(
        celery_app.conf.beat_schedule,
        "configured",
        {"task": TOOL_EXECUTION_TASK, "schedule": HOUR, "kwargs": {"n": "c"}},
    )

    beat.set_up()

    assert [row.name for row in await store.read_all()] == ["job"]
    assert await store.read("configured") is None
    assert await store.exists("configured") is False


async def test_a_schedule_takes_the_name_of_an_entry_gone_from_the_setting_and_stays(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as configured:
        configured.setitem(
            celery_app.conf.beat_schedule,
            "configured",
            {"task": TOOL_EXECUTION_TASK, "schedule": HOUR, "kwargs": {"n": "c"}},
        )
        beat.set_up()

    await store.write(record("configured", HOURLY))

    assert [row.name for row in await store.read_all()] == ["configured"]
    beat.set_up()
    assert [row.name for row in await store.read_all()] == ["configured"]


async def test_an_entry_without_its_task_raises(stub_app: Any, store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", HOURLY))
    client = stub_app.clients.client
    definition = json.loads(await client.hget("redbeat:job", "definition"))
    del definition["task"]
    await client.hset("redbeat:job", "definition", json.dumps(definition))
    with pytest.raises(KeyError, match="task"):
        await store.read_all()
