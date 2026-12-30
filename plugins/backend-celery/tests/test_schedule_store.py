"""The Celery schedule store: a record saved as the RedBeat entry of its name."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import redis.asyncio as redis_py
from redbeat import RedBeatSchedulerEntry
from redis.asyncio.client import Pipeline
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleRecord,
    ScheduleRowError,
)
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.redbeat_mapping import to_celery_schedule
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

from ._beat_clock import HOUR, HOURLY, Beat, record
from .conftest import SCHEDULE_OWNERSHIP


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
                options=written["options"],
                enabled=not paused,
                app=celery_app,
            ).save()

            assert written == json.loads(await client.hget("redbeat:nightly", "definition"))


@pytest.mark.usefixtures("beat")
async def test_write_stores_the_ownership_beside_the_entry_and_set_ownership_rewrites_it_and_the_key_pair_alone(
    store: CeleryScheduleStore,
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    before = await store.read("nightly")
    assert before is not None
    assert before.ownership == SCHEDULE_OWNERSHIP

    keyed = _keyed(runs_as="key-1", runs_as_fingerprint="fp-1", visibility="shared", shared_with="*")
    assert await store.set_ownership("nightly", keyed) is True
    assert await store.read("nightly") == before.model_copy(
        update={
            "ownership": keyed.stored_ownership(),
            "kwargs": {**before.kwargs, SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"},
        }
    )

    assert await store.set_ownership("nightly", _keyed()) is True
    assert await store.read("nightly") == before


def _keyed(**fields: Any) -> OwnedSchedule:
    return OwnedSchedule(owner="deployment", **fields)


_REFUSAL = ScheduleRowError(message="refused", at_iso="2026-02-01T00:00:00+00:00")


@pytest.mark.usefixtures("beat")
async def test_a_hash_without_a_definition_is_no_schedule(stub_app: Any, store: CeleryScheduleStore) -> None:
    client = stub_app.clients.client
    await client.hset("redbeat:nightly", "fire_error", _REFUSAL.model_dump_json())
    stray = await client.hgetall("redbeat:nightly")
    assert await store.exists("nightly") is False
    assert await store.set_ownership("nightly", _keyed()) is False
    assert await store.set_fire_error("nightly", None) is False
    assert await client.hgetall("redbeat:nightly") == stray
    assert await store.delete("nightly") is False


_FAILED = ScheduleRowError(message="the target is down", at_iso="2026-02-03T00:00:00+00:00")
_OLDER = ScheduleRowError(message="older", at_iso="2026-01-01T00:00:00+00:00")
_AT_ONCE = ScheduleRowError(message="written at the read's moment", at_iso=_REFUSAL.at_iso)
_NEWER = ScheduleRowError(message="newer", at_iso="2026-02-02T00:00:00+00:00")


@pytest.mark.usefixtures("beat")
@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize("held", [None, _REFUSAL, _OLDER], ids=["cleared", "as-read", "older"])
async def test_a_fire_s_outcome_replaces_an_error_not_written_since_the_fire_s_read(
    store: CeleryScheduleStore, held: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    await store.set_fire_error("nightly", held)

    assert await store.set_fire_outcome("nightly", outcome, read=_REFUSAL) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == outcome


@pytest.mark.usefixtures("beat")
@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize(
    ("held", "read"),
    [(_NEWER, _REFUSAL), (_AT_ONCE, _REFUSAL), (_REFUSAL, None)],
    ids=["newer", "at-once", "none-read"],
)
async def test_an_error_written_since_the_fire_s_read_stands_over_its_outcome(
    store: CeleryScheduleStore, held: ScheduleRowError, read: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    await store.set_fire_error("nightly", held)

    assert await store.set_fire_outcome("nightly", outcome, read=read) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == held


@pytest.mark.usefixtures("beat")
@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_a_fire_s_outcome_of_a_schedule_not_stored_writes_nothing(
    stub_app: Any, store: CeleryScheduleStore, outcome: ScheduleRowError | None
) -> None:
    assert await store.set_fire_outcome("gone", outcome, read=None) is False
    assert await stub_app.clients.client.keys("*") == []


# --- an act on a schedule another act changes meanwhile ------------------------


def _before_the_first_write(monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[Any]]) -> Callable[[], bool]:
    """Land ``act`` just before Redis first runs a hash write, alone or in a transaction; whether it landed."""
    landed = False
    alone, batch = redis_py.Redis.execute_command, Pipeline.execute

    async def land(names: set[Any]) -> None:
        nonlocal landed
        if not landed and names & {"HSET", "HDEL"}:
            landed = True
            await act()

    async def execute_command(self: Any, *args: Any, **options: Any) -> Any:
        await land({args[0]})
        return await alone(self, *args, **options)

    async def execute(self: Any, raise_on_error: bool = True) -> Any:
        await land({args[0] for args, _ in self.command_stack})
        return await batch(self, raise_on_error)

    monkeypatch.setattr(redis_py.Redis, "execute_command", execute_command)
    monkeypatch.setattr(Pipeline, "execute", execute)
    return lambda: landed


_EDITS: list[Any] = [
    pytest.param(lambda store: store.update("nightly", cadence=HOURLY, next_run_at_ts=None), id="cadence"),
    pytest.param(lambda store: store.update("nightly", cadence=None, next_run_at_ts=2_000_000_000.0), id="next-run"),
    pytest.param(lambda store: store.set_paused("nightly", True), id="pause"),
    pytest.param(lambda store: store.set_ownership("nightly", _keyed(enabled=False)), id="ownership"),
    pytest.param(lambda store: store.set_fire_error("nightly", _REFUSAL), id="fire-error"),
    pytest.param(lambda store: store.set_fire_outcome("nightly", _REFUSAL, read=None), id="fire-outcome"),
]


@pytest.mark.usefixtures("beat")
@pytest.mark.parametrize("edit", _EDITS)
async def test_an_edit_of_a_schedule_deleted_while_it_is_made_is_told_it_is_gone_and_stores_nothing(
    stub_app: Any,
    store: CeleryScheduleStore,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[CeleryScheduleStore], Awaitable[bool]],
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    landed = _before_the_first_write(monkeypatch, lambda: store.delete("nightly"))

    assert await edit(store) is False
    assert landed()
    assert await stub_app.clients.client.keys("*") == []
    assert await store.read_all() == []


@pytest.mark.usefixtures("beat")
async def test_an_edit_is_made_on_the_schedule_as_it_stands_when_it_lands(
    store: CeleryScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    landed = _before_the_first_write(monkeypatch, lambda: store.set_paused("nightly", True))

    assert await store.update("nightly", cadence=HOURLY, next_run_at_ts=None) is True
    assert landed()
    stored = await store.read("nightly")
    assert stored is not None
    assert (stored.cadence, stored.paused) == (HOURLY, True)


@pytest.mark.usefixtures("beat")
@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_an_error_written_while_a_fire_s_outcome_is_stored_stands(
    store: CeleryScheduleStore, monkeypatch: pytest.MonkeyPatch, outcome: ScheduleRowError | None
) -> None:
    await store.write(_record(IntervalCadence(every=30)))
    await store.set_fire_error("nightly", _REFUSAL)
    landed = _before_the_first_write(monkeypatch, lambda: store.set_fire_error("nightly", _NEWER))

    assert await store.set_fire_outcome("nightly", outcome, read=_REFUSAL) is True
    assert landed()
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == _NEWER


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
