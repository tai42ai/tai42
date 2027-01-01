"""The Celery backend's schedule tools as the registry serves them, over the RedBeat store."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import ScheduleRowError, UnsupportedScheduleError
from tai42_kit.backend.stored_schedules import stored_schedule_records
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG, SCHEDULE_TARGET_KIND_ARG, platform_schedule_write

import tai42_backend_celery.core.schedule_store as schedule_store
from tai42_backend_celery.core.settings import celery_settings
from tai42_backend_celery.core.tasks import tool_execution

from ._beat_clock import HOURLY, SCHEDULE_OWNERSHIP, SCHEDULE_OWNERSHIP_JSON, SCHEDULE_OWNERSHIP_ROW, record
from .conftest import FakeRedis


@pytest.fixture
def tools(stub_app: Any) -> SimpleNamespace:
    """The registered tools, by name."""
    return SimpleNamespace(**stub_app.tools.registered)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keywords of each ``tool_execution`` job sent."""
    jobs: list[dict[str, Any]] = []

    def apply_async(**options: Any) -> SimpleNamespace:
        jobs.append(options)
        return SimpleNamespace(id=f"task-{len(jobs)}")

    monkeypatch.setattr(tool_execution, "apply_async", apply_async)
    return jobs


async def _exported() -> list[dict[str, Any]]:
    """Every stored schedule's record, as a backup holds it."""
    return [record.model_dump(mode="json") for record in await stored_schedule_records()]


# --- narrowed schedule error handling ------------------------------------

_TOOL_ARG = celery_settings().tool_name_arg
_INTERVAL_5 = {"__type__": "interval", "every": 5.0, "relative": False}
#: The entry hash's ``meta`` field, as RedBeat writes it for an entry that has not fired.
_META = json.dumps({"last_run_at": {"__type__": "datetime", "year": 2026, "month": 2, "day": 1, "timezone": "UTC"}})
#: The same with a next run set, far ahead.
_META_AHEAD = json.dumps({**json.loads(_META), "next_run_at": 32503680000.0})
_DEF_5 = json.dumps(
    {
        "name": "job",
        "task": "celery.tool_execution",
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo"},
        "schedule": _INTERVAL_5,
        "enabled": True,
    }
)


def _definition(name: str, *, enabled: bool = True, tool: str = "echo") -> str:
    return json.dumps(
        {
            "name": name,
            "task": "celery.tool_execution",
            "args": [],
            "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: tool},
            "schedule": _INTERVAL_5,
            "enabled": enabled,
        }
    )


@pytest.mark.parametrize("name", ["backend_get_schedule", "backend_update_schedule"])
async def test_a_malformed_definition_raises(stub_app, tools, name):
    """A definition that is not JSON is no schedule the tools can read: they raise, never reply a guess."""
    stub_app.clients.client = FakeRedis(
        hashes={"redbeat:job": {"definition": "{not json", "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    with pytest.raises(json.JSONDecodeError):
        await getattr(tools, name)("job", **({"new_schedule": 10} if name == "backend_update_schedule" else {}))


async def test_get_schedule_reads_the_score_under_the_entry_key(stub_app, tools):
    stub_app.clients.client = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    out = await tools.backend_get_schedule("job")
    assert out["next_run_at_ts"] == 55.0
    assert out["target_name"] == "echo"


@pytest.mark.parametrize("name", [":lock", ":statics", ":schedule"])
async def test_a_name_of_redbeat_s_own_keys_is_no_schedule_to_any_tool(stub_app, tools, store, beat, name):
    await store.write(record("job", HOURLY))
    client = stub_app.clients.client
    await client.set("redbeat::lock", "held")
    await client.sadd("redbeat::statics", "static")
    not_found = {"status": "not_found", "name": name}
    assert await tools.backend_get_schedule(name) == not_found
    assert await tools.backend_update_schedule(name, new_schedule=30) == not_found
    assert await tools.backend_delete_schedule(name) == not_found
    assert await tools.backend_schedule_exists(name) is False
    assert await client.get("redbeat::lock") == b"held"
    assert await client.smembers("redbeat::statics") == {b"static"}
    assert [row["name"] for row in await tools.backend_list_schedules()] == ["job"]


async def test_get_schedule_not_found(stub_app, tools):
    stub_app.clients.client = FakeRedis()
    out = await tools.backend_get_schedule("missing")
    assert out == {"status": "not_found", "name": "missing"}


async def test_update_schedule_sets_schedule_and_next_run(stub_app, tools):
    redis = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "meta": _META, "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    stub_app.clients.client = redis
    out = await tools.backend_update_schedule("job", new_schedule=30, next_run_at_ts=1000.0)
    assert out["status"] == "updated"
    assert out["previous_schedule"] == {"kind": "interval", "every": 5.0, "relative": False}
    assert out["new_schedule"] == {"kind": "interval", "every": 30.0, "relative": False}
    # The stored definition carries RedBeat's own shape, written by the mapper.
    stored = json.loads(redis.hashes["redbeat:job"]["definition"])
    assert stored["schedule"] == {"__type__": "interval", "every": 30.0, "relative": False}
    assert out["next_run_at_ts"] == 1000.0
    # The zset member is the entry KEY (what Beat loads), never the bare name.
    assert redis.zset == {"redbeat:job": 1000.0}
    assert json.loads(redis.hashes["redbeat:job"]["meta"]) == {**json.loads(_META), "next_run_at": 1000.0}


async def test_update_schedule_nothing_to_do_is_skipped(stub_app, tools):
    stub_app.clients.client = FakeRedis(
        hashes={"redbeat:job": {"definition": _DEF_5, "ownership": SCHEDULE_OWNERSHIP_JSON}}
    )
    out = await tools.backend_update_schedule("job")
    assert out["status"] == "skipped"


async def test_resume_pause_and_delete_schedule(stub_app, tools):
    # The zset member is the full entry key, exactly as RedBeat stores it.
    redis = FakeRedis(
        hashes={
            "redbeat:job": {
                "definition": _definition("job", enabled=False),
                "meta": _META_AHEAD,
                "ownership": SCHEDULE_OWNERSHIP_JSON,
            }
        },
        zset={"redbeat:job": 123.0},
    )
    stub_app.clients.client = redis

    out = await tools.backend_resume_schedule("job")
    assert out == {"status": "resumed", "name": "job"}
    assert json.loads(redis.hashes["redbeat:job"]["definition"])["enabled"] is True
    assert redis.zset == {"redbeat:job": 123.0}

    out = await tools.backend_pause_schedule("job")
    assert out == {"status": "paused", "name": "job"}
    assert json.loads(redis.hashes["redbeat:job"]["definition"])["enabled"] is False
    assert redis.zset == {"redbeat:job": 123.0}

    out = await tools.backend_delete_schedule("job")
    assert out == {"status": "deleted", "name": "job"}
    assert redis.hashes == {}
    assert redis.zset == {}  # the entry-key member left the zset with the hash


async def test_resume_pause_not_found(stub_app, tools):
    stub_app.clients.client = FakeRedis()
    assert (await tools.backend_resume_schedule("nope"))["status"] == "not_found"
    assert (await tools.backend_pause_schedule("nope"))["status"] == "not_found"


async def test_schedule_exists(stub_app, tools):
    stub_app.clients.client = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}}
    )
    assert await tools.backend_schedule_exists("job") is True
    assert await tools.backend_schedule_exists("other") is False


async def test_list_schedules_reports_bare_names_scores_and_paused(stub_app, tools):
    """Members arrive as entry keys; the reported name is the bare schedule name
    and ``paused`` is read from each entry's definition."""
    stub_app.clients.client = FakeRedis(
        hashes={
            "redbeat:a": {"definition": _definition("a"), "ownership": SCHEDULE_OWNERSHIP_JSON},
            "redbeat:b": {
                "definition": _definition("b", enabled=False, tool="alerts"),
                "ownership": SCHEDULE_OWNERSHIP_JSON,
            },
        },
        zset={"redbeat:a": 1800000000.0, "redbeat:b": 1700000000.0},
    )
    out = await tools.backend_list_schedules()
    by_name = {row["name"]: row for row in out}
    assert set(by_name) == {"a", "b"}
    assert by_name["a"]["paused"] is False
    assert by_name["a"]["next_run_at_ts"] == 1800000000.0
    assert by_name["a"]["next_run_at_iso"].startswith("2027-")
    assert by_name["b"]["paused"] is True
    assert by_name["b"]["next_run_at_ts"] == 1700000000.0
    assert by_name["b"]["next_run_at_iso"].startswith("2023-")
    # Typed rows: the fired tool and the cadence, never the stored kwargs.
    assert by_name["a"]["target_name"] == "echo"
    assert by_name["b"]["target_name"] == "alerts"
    assert by_name["a"]["cadence"] == {"kind": "interval", "every": 5.0, "relative": False}
    assert set(by_name["a"]) == {
        "name",
        "target_kind",
        "target_name",
        "cadence",
        "paused",
        "next_run_at_ts",
        "next_run_at_iso",
        "error",
    } | set(SCHEDULE_OWNERSHIP_ROW)


async def test_list_schedules_entry_without_the_tool_key_raises(stub_app, tools):
    stub_app.clients.client = FakeRedis(
        hashes={
            "redbeat:a": {
                "definition": json.dumps(
                    {
                        "name": "a",
                        "task": "celery.tool_execution",
                        "kwargs": {},
                        "schedule": _INTERVAL_5,
                        "enabled": True,
                    }
                ),
                "ownership": SCHEDULE_OWNERSHIP_JSON,
            }
        },
        zset={"redbeat:a": 0.0},
    )
    with pytest.raises(ValueError, match="carries no 'backend_tool_name' or no 'backend_schedule_target_kind'"):
        await tools.backend_list_schedules()


async def test_list_schedules_dangling_zset_member_raises(stub_app, tools):
    """A zset member with no backing entry hash must raise, not be listed
    half-shaped."""
    stub_app.clients.client = FakeRedis(zset={"redbeat:ghost": 0.0})
    with pytest.raises(KeyError, match="no 'definition'"):
        await tools.backend_list_schedules()


class _ConcurrentDeleteRedis(FakeRedis):
    """Simulates an entry deleted between the zrange snapshot and the atomic
    per-member read: just before the batch touching the victim executes, both
    its hash and its zset member are removed (a whole-entry delete landing
    mid-listing)."""

    def __init__(self, victim: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._victim = victim

    def on_pipeline_execute(self, commands: list[tuple[str, tuple[Any, ...]]]) -> None:
        if any(self._victim in args for _name, args in commands):
            self.hashes.pop(self._victim, None)
            self.zset.pop(self._victim, None)


async def test_list_schedules_omits_entry_deleted_after_snapshot(stub_app, tools):
    """An entry legitimately deleted between the zset snapshot and the hash
    read (member and hash both gone) is omitted — a consistent read of its
    absence, not a spurious dangling-member error."""
    stub_app.clients.client = _ConcurrentDeleteRedis(
        "redbeat:victim",
        hashes={"redbeat:live": {"definition": _definition("live"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:live": 10.0, "redbeat:victim": 20.0},
    )
    out = await tools.backend_list_schedules()
    assert [row["name"] for row in out] == ["live"]


async def test_export_schedules_omits_entry_deleted_after_snapshot(stub_app):
    """Same concurrent-delete semantics for the read of every schedule's record."""
    live_definition = {
        "name": "live",
        "task": "celery.tool_execution",
        "args": [],
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo"},
        "schedule": {"__type__": "interval", "every": 30.0, "relative": False},
        "enabled": True,
    }
    stub_app.clients.client = _ConcurrentDeleteRedis(
        "redbeat:victim",
        hashes={"redbeat:live": {"definition": json.dumps(live_definition), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:live": 10.0, "redbeat:victim": 20.0},
    )
    exported = await _exported()
    assert [rec["name"] for rec in exported] == ["live"]


class _DeleteThenRecreateRedis(FakeRedis):
    """Simulates a whole-entry delete plus an atomic re-create (RedBeat's
    ``save``) straddling the listing's per-member read: the victim is already
    deleted when its row is read, and the re-create lands immediately after
    the first standalone read touching it. At no instant does a zset member
    exist without its backing hash, so the listing must omit the victim as a
    consistent deletion — reading ``definition`` and zset membership as two
    separate commands would instead pair the delete's missing hash with the
    re-create's zset member and raise a spurious dangling-member error."""

    def __init__(self, victim: str, recreate_definition: str, snapshot_score: float, **kwargs) -> None:
        super().__init__(**kwargs)
        self._victim = victim
        self._recreate_definition = recreate_definition
        self._snapshot_score = snapshot_score

    async def zrange(self, zset: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        # The snapshot was taken before the delete: it still lists the victim.
        rows = await super().zrange(zset, start, end, withscores=withscores)
        victim = (self._victim.encode(), self._snapshot_score) if withscores else self._victim.encode()
        return [*rows, victim]

    async def hget(self, key: str, field: str) -> Any:
        value = await super().hget(key, field)
        if key == self._victim:
            # The atomic re-create (hash + member in one transaction) lands
            # right after this standalone read.
            self.hashes[self._victim] = {"definition": self._recreate_definition, "ownership": SCHEDULE_OWNERSHIP_JSON}
            self.zset[self._victim] = 0.0
        return value


async def test_list_schedules_tolerates_delete_then_recreate_around_the_read(stub_app, tools):
    """A delete plus atomic re-create straddling the per-member read must not
    raise: the store never held a dangling member, and the atomic
    definition+membership read only ever observes consistent states."""
    stub_app.clients.client = _DeleteThenRecreateRedis(
        "redbeat:victim",
        _definition("victim"),
        20.0,
        hashes={"redbeat:live": {"definition": _definition("live"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:live": 10.0},
    )
    out = await tools.backend_list_schedules()
    assert [row["name"] for row in out] == ["live"]


async def test_export_includes_a_paused_entry(stub_app):
    """A paused schedule is resumable, so the export carries it, marked paused."""
    running_def = {
        "name": "running-one",
        "task": "celery.tool_execution",
        "args": [],
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo"},
        "schedule": {"__type__": "interval", "every": 30.0, "relative": False},
        "enabled": True,
    }
    paused_def = {
        "name": "paused-one",
        "task": "celery.tool_execution",
        "args": [],
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "alerts"},
        "schedule": {"__type__": "interval", "every": 60.0, "relative": False},
        "enabled": False,
    }
    stub_app.clients.client = FakeRedis(
        hashes={
            "redbeat:running-one": {"definition": json.dumps(running_def), "ownership": SCHEDULE_OWNERSHIP_JSON},
            "redbeat:paused-one": {"definition": json.dumps(paused_def), "ownership": SCHEDULE_OWNERSHIP_JSON},
        },
        zset={"redbeat:running-one": 100.0, "redbeat:paused-one": 100.0},
    )
    exported = await _exported()
    by_name = {rec["name"]: rec for rec in exported}
    assert set(by_name) == {"running-one", "paused-one"}
    assert by_name["paused-one"]["paused"] is True
    assert by_name["paused-one"]["target_name"] == "alerts"
    assert by_name["paused-one"]["kwargs"] == {}


async def test_export_schedules_tolerates_delete_then_recreate_around_the_read(stub_app):
    """Same delete-plus-re-create semantics for the read of every schedule's record."""
    live_definition = {
        "name": "live",
        "task": "celery.tool_execution",
        "args": [],
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo"},
        "schedule": {"__type__": "interval", "every": 30.0, "relative": False},
        "enabled": True,
    }
    stub_app.clients.client = _DeleteThenRecreateRedis(
        "redbeat:victim",
        _definition("victim"),
        20.0,
        hashes={"redbeat:live": {"definition": json.dumps(live_definition), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:live": 10.0},
    )
    exported = await _exported()
    assert [rec["name"] for rec in exported] == ["live"]


async def test_delete_schedule_removes_the_member_and_the_hash_in_one_transaction(stub_app, tools):
    """A member or a hash left alone for a moment is one the beat's claim could bring back to a dangling member."""
    batches: list[set[str]] = []

    class _BatchRecordingRedis(FakeRedis):
        def on_pipeline_execute(self, commands: list[tuple[str, tuple[Any, ...]]]) -> None:
            batches.append({name for name, _ in commands})

    redis = _BatchRecordingRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 1.0},
    )
    stub_app.clients.client = redis
    out = await tools.backend_delete_schedule("job")
    assert out == {"status": "deleted", "name": "job"}
    assert [batch for batch in batches if batch & {"zrem", "delete"}] == [{"hexists", "zrem", "delete"}]
    assert (redis.hashes, redis.zset) == ({}, {})


# --- export / import round-trip ------------------------------------------


_INTERVAL_RECORD = {
    "name": "nightly-sync",
    "target_kind": "tool",
    "target_name": "my_tool",
    "args": [],
    "kwargs": {"payload": "x"},
    "cadence": {"kind": "interval", "every": 30.0, "relative": False},
    "paused": False,
    "ownership": SCHEDULE_OWNERSHIP.model_dump(mode="json"),
}

_CRONTAB_RECORD = {
    "name": "weekday-report",
    "target_kind": "tool",
    "target_name": "report_tool",
    "args": [],
    "kwargs": {},
    "cadence": {
        "kind": "crontab",
        "minute": "0",
        "hour": "9",
        "day_of_month": "*",
        "month_of_year": "*",
        "day_of_week": "1",
    },
    "paused": True,
    "ownership": SCHEDULE_OWNERSHIP.model_dump(mode="json"),
}

_EMPTY_ERRORS: list = []


@pytest.fixture
def platform_write() -> Iterator[None]:
    """The import dispatched inside the platform's own schedule write, as the backup restore enters it."""
    with platform_schedule_write():
        yield


@pytest.mark.usefixtures("platform_write")
async def test_import_then_export_round_trips_interval_and_crontab(fake_redis, tools):
    """Interval + crontab records survive an import/export cycle through ``ScheduleRecord``:
    the tool (stored under the backend's own non-default key), kwargs, cadence, and paused
    all come back unchanged."""
    result = await tools.backend_import_schedules([_INTERVAL_RECORD, _CRONTAB_RECORD])
    assert result == {"created": 2, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": _EMPTY_ERRORS}

    stored = json.loads(fake_redis.hashes["redbeat:nightly-sync"]["definition"])
    assert stored["kwargs"] == {
        "payload": "x",
        SCHEDULE_DOOR_ARG: "nightly-sync",
        SCHEDULE_TARGET_KIND_ARG: "tool",
        _TOOL_ARG: "my_tool",
    }

    exported = await _exported()
    by_name = {rec["name"]: rec for rec in exported}
    assert by_name["nightly-sync"] == _INTERVAL_RECORD
    assert by_name["weekday-report"] == _CRONTAB_RECORD


@pytest.mark.usefixtures("platform_write")
async def test_import_overwrite_replaces_existing(fake_redis, tools):
    """Under ``overwrite`` a re-import of the same name replaces it, counted 'updated'."""
    first = await tools.backend_import_schedules([_INTERVAL_RECORD])
    assert first == {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": _EMPTY_ERRORS}

    changed = dict(_INTERVAL_RECORD, cadence={"kind": "interval", "every": 99.0, "relative": False})
    second = await tools.backend_import_schedules([changed], "overwrite")
    assert second == {"created": 0, "updated": 1, "skipped": 0, "skipped_existing": [], "errors": _EMPTY_ERRORS}

    exported = await _exported()
    assert len(exported) == 1  # upsert, not a duplicate
    assert exported[0]["cadence"]["every"] == 99.0  # the replacement applied


@pytest.mark.usefixtures("platform_write")
async def test_import_skip_leaves_existing_untouched(fake_redis, tools):
    """Under ``skip`` (the default the host forwards) an existing name is left in
    place — not re-applied — and its index listed in ``skipped_existing``."""
    first = await tools.backend_import_schedules([_INTERVAL_RECORD], "skip")
    assert first == {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": _EMPTY_ERRORS}

    changed = dict(_INTERVAL_RECORD, cadence={"kind": "interval", "every": 99.0, "relative": False})
    second = await tools.backend_import_schedules([changed], "skip")
    assert second == {"created": 0, "updated": 0, "skipped": 0, "skipped_existing": [0], "errors": _EMPTY_ERRORS}

    exported = await _exported()
    assert len(exported) == 1
    assert exported[0]["cadence"]["every"] == 30.0  # the original is untouched


@pytest.mark.usefixtures("platform_write")
async def test_import_an_old_format_record_is_a_per_row_error(fake_redis, tools):
    """A row in the old ``schedule``/no-``tool`` shape fails ``ScheduleRecord`` and lands in
    'errors' loudly; valid siblings still import."""
    old = {
        "name": "broken",
        "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "x"},
        "schedule": {"__type__": "interval", "every": 30.0, "relative": False},
        "paused": False,
    }
    result = await tools.backend_import_schedules([_INTERVAL_RECORD, old])
    assert result["created"] == 1
    assert result["updated"] == 0
    assert len(result["errors"]) == 1
    assert result["errors"][0]["index"] == 1
    assert result["errors"][0]["name"] == "broken"
    assert result["errors"][0]["error"]
    assert "redbeat:broken" not in fake_redis.hashes


@pytest.mark.usefixtures("platform_write")
async def test_import_a_non_positive_interval_is_a_per_row_error(fake_redis, tools):
    broken = dict(_INTERVAL_RECORD, name="bad-interval", cadence={"kind": "interval", "every": -5})
    result = await tools.backend_import_schedules([_INTERVAL_RECORD, broken])
    assert result["created"] == 1
    assert len(result["errors"]) == 1
    assert result["errors"][0]["name"] == "bad-interval"
    assert "every" in result["errors"][0]["error"]
    assert "redbeat:bad-interval" not in fake_redis.hashes


@pytest.mark.usefixtures("platform_write")
async def test_import_refuses_a_crontab_matching_no_time_before_anything_is_written(fake_redis, tools):
    never = dict(_CRONTAB_RECORD, name="never", cadence={"kind": "crontab", "expression": "0 0 31 2 *"})
    result = await tools.backend_import_schedules([never])
    assert result["created"] == 0
    (error,) = result["errors"]
    assert error["name"] == "never"
    assert "the celery backend cannot fire this cadence" in error["error"]
    assert "redbeat:never" not in fake_redis.hashes


@pytest.mark.usefixtures("platform_write")
async def test_import_refuses_a_name_of_redbeat_s_own_keys_before_anything_is_written(fake_redis, tools):
    result = await tools.backend_import_schedules([dict(_INTERVAL_RECORD, name=":lock"), _INTERVAL_RECORD])
    assert result["created"] == 1
    (error,) = result["errors"]
    assert error["name"] == ":lock"
    assert (
        "the celery backend cannot hold a schedule named ':lock': "
        "a name starting with ':' is one of RedBeat's own keys" in error["error"]
    )
    assert set(fake_redis.hashes) == {"redbeat:nightly-sync"}


@pytest.mark.usefixtures("platform_write")
async def test_import_keeps_a_relative_interval(fake_redis, tools):
    relative = dict(_INTERVAL_RECORD, cadence={"kind": "interval", "every": 30.0, "relative": True})
    result = await tools.backend_import_schedules([relative])
    assert result["errors"] == []
    stored = json.loads(fake_redis.hashes["redbeat:nightly-sync"]["definition"])
    assert stored["schedule"] == {"__type__": "interval", "every": 30.0, "relative": True}
    (exported,) = await _exported()
    assert exported["cadence"]["relative"] is True


async def test_export_raises_when_definition_missing(fake_redis):
    """A zset member with no backing definition is an error, never skipped."""
    fake_redis.zset["redbeat:ghost"] = 0.0  # listed but no hash written
    with pytest.raises(KeyError, match="ghost"):
        await stored_schedule_records()


async def test_export_raises_on_an_entry_without_the_tool_key(fake_redis):
    definition = {
        "name": "orphan",
        "task": "celery.tool_execution",
        "args": [],
        "kwargs": {},
        "schedule": _INTERVAL_5,
        "enabled": True,
    }
    fake_redis.hashes["redbeat:orphan"] = {
        "definition": json.dumps(definition),
        "ownership": SCHEDULE_OWNERSHIP_JSON,
    }
    fake_redis.zset["redbeat:orphan"] = 0.0
    with pytest.raises(
        ValueError, match="schedule 'orphan' carries no 'backend_tool_name' or no 'backend_schedule_target_kind'"
    ):
        await stored_schedule_records()


async def test_update_schedule_not_found(stub_app, tools):
    stub_app.clients.client = FakeRedis()
    out = await tools.backend_update_schedule("missing", new_schedule=10)
    assert out["status"] == "not_found"


async def test_update_schedule_cadence_alone_takes_the_new_cadence_s_next_run(stub_app, tools):
    redis = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "meta": _META, "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 70.0},
    )
    stub_app.clients.client = redis
    out = await tools.backend_update_schedule("job", new_schedule="0 9 * * 1")
    assert out["new_schedule"]["kind"] == "crontab"
    first_run = datetime.fromtimestamp(out["next_run_at_ts"], UTC)
    assert (first_run.weekday(), first_run.hour, first_run.minute, first_run.second) == (0, 9, 0, 0)
    assert first_run > datetime.now(UTC)
    assert redis.zset == {"redbeat:job": out["next_run_at_ts"]}


_CANNOT_FIRE = ["61 * * * *", "0 0 31 2 *"]
_CANNOT_FIRE_IDS = ["invalid", "matches-no-time"]


@pytest.mark.parametrize("cron", _CANNOT_FIRE, ids=_CANNOT_FIRE_IDS)
@pytest.mark.parametrize("next_run_at_ts", [None, 1000.0], ids=["kept", "given"])
async def test_update_refuses_a_crontab_celery_cannot_fire_keeping_the_old(stub_app, tools, cron, next_run_at_ts):
    redis = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 70.0},
    )
    stub_app.clients.client = redis
    with pytest.raises(UnsupportedScheduleError, match="the celery backend cannot fire this cadence"):
        await tools.backend_update_schedule("job", new_schedule=cron, next_run_at_ts=next_run_at_ts)
    assert redis.hashes["redbeat:job"]["definition"] == _definition("job")
    assert redis.zset == {"redbeat:job": 70.0}


async def test_update_schedule_next_run_in_ms_takes_precedence(stub_app, tools):
    redis = FakeRedis(
        hashes={"redbeat:job": {"definition": _DEF_5, "meta": _META, "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    stub_app.clients.client = redis
    out = await tools.backend_update_schedule("job", next_run_in_ms=0, next_run_at_ts=1.0)
    assert out["status"] == "updated"
    # next_run_in_ms wins over the absolute timestamp: the score is "now", not 1.0.
    assert redis.zset["redbeat:job"] > 1.0


def test_the_redbeat_store_client_takes_the_full_connection_settings(monkeypatch, stub_app):
    """The schedule store leases the RedBeat store with every ``CELERY_REDBEAT_*`` connection setting, read as bytes."""
    from tai42_kit.clients.impl.redis import RedisClient

    from tai42_backend_celery.core.settings import CelerySettings

    for key in ("CELERY_REDBEAT_REDIS_URL", "TAI_DEFAULT_REDIS_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_URL", "redis://beat:6379/5")
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_MAX_CONNECTIONS", "7")
    monkeypatch.setenv("CELERY_REDBEAT_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CELERY_REDBEAT_SOCKET_TIMEOUT", "3")
    monkeypatch.setattr(schedule_store, "celery_settings", CelerySettings)
    seen: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(
        stub_app.clients, "client_ctx", lambda client_cls, **kwargs: seen.append((client_cls, kwargs)) or object()
    )

    schedule_store._redbeat_redis()

    assert seen == [
        (
            RedisClient,
            {
                "url": "redis://beat:6379/5",
                "max_connections": 7,
                "decode_responses": False,
                "env_prefix": "CELERY_REDBEAT_",
                "retry_attempts": 2,
                "socket_timeout": 3.0,
            },
        )
    ]


# --- the replies, one shape on every backend ----------------------------


def _reply_definition(name: str, *, enabled: bool = True) -> str:
    return json.dumps(
        {
            "name": name,
            "task": "celery.tool_execution",
            "args": [],
            "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo", "x": 1},
            "schedule": _INTERVAL_5,
            "enabled": enabled,
        }
    )


def _key(name: str) -> str:
    return celery_settings().redbeat_task_key(name)


def _tool(stub_app: Any, name: str) -> Any:
    return stub_app.tools.registered[name]


def test_pause_schedule_takes_only_the_name(stub_app):
    assert list(inspect.signature(_tool(stub_app, "backend_pause_schedule")).parameters) == ["name"]


async def test_run_schedule_now_replies_status_and_name(stub_app, sent, plain_tool):
    stub_app.clients.client = FakeRedis(
        hashes={_key("job"): {"definition": _reply_definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}}
    )
    assert await _tool(stub_app, "backend_run_schedule_now")("job") == {"status": "queued", "name": "job"}
    kwargs = {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: plain_tool, "x": 1}
    assert sent == [{"args": [], "kwargs": kwargs, "kwargsrepr": str(kwargs)}]


async def test_update_without_a_change_replies_the_one_skipped_text(stub_app):
    stub_app.clients.client = FakeRedis(
        hashes={_key("job"): {"definition": _reply_definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}}
    )
    assert await _tool(stub_app, "backend_update_schedule")("job") == {
        "status": "skipped",
        "name": "job",
        "message": "No changes provided; nothing updated.",
    }


async def test_update_of_an_absent_schedule_replies_status_and_name(stub_app):
    stub_app.clients.client = FakeRedis()
    assert await _tool(stub_app, "backend_update_schedule")("job", new_schedule=30) == {
        "status": "not_found",
        "name": "job",
    }


async def test_update_reply_carries_the_one_updated_shape(stub_app):
    stub_app.clients.client = FakeRedis(
        hashes={
            _key("job"): {"definition": _reply_definition("job"), "meta": _META, "ownership": SCHEDULE_OWNERSHIP_JSON}
        }
    )
    out = await _tool(stub_app, "backend_update_schedule")("job", next_run_at_ts=1000.0)
    assert set(out) == {"status", "name", "previous_schedule", "new_schedule", "next_run_at_ts", "next_run_at_iso"}


async def test_delete_of_an_absent_schedule_is_not_found(stub_app):
    stub_app.clients.client = FakeRedis()
    assert await _tool(stub_app, "backend_delete_schedule")("ghost") == {"status": "not_found", "name": "ghost"}


async def test_list_includes_a_paused_schedule(stub_app):
    stub_app.clients.client = FakeRedis(
        hashes={
            _key("on"): {"definition": _reply_definition("on"), "ownership": SCHEDULE_OWNERSHIP_JSON},
            _key("off"): {"definition": _reply_definition("off", enabled=False), "ownership": SCHEDULE_OWNERSHIP_JSON},
        },
        zset={_key("on"): 100.0, _key("off"): 200.0},
    )
    rows = await _tool(stub_app, "backend_list_schedules")()
    assert {row["name"]: row["paused"] for row in rows} == {"on": False, "off": True}
    assert {row["name"]: row["next_run_at_ts"] for row in rows} == {"on": 100.0, "off": 200.0}


async def test_get_replies_the_schedule_detail(stub_app):
    stub_app.clients.client = FakeRedis(
        hashes={_key("job"): {"definition": _reply_definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={_key("job"): 0.0},
    )
    assert await _tool(stub_app, "backend_get_schedule")("job") == {
        "name": "job",
        "target_kind": "tool",
        "target_name": "echo",
        "args": [],
        "kwargs": {"x": 1},
        "cadence": {"kind": "interval", "every": 5.0, "relative": False},
        "paused": False,
        **SCHEDULE_OWNERSHIP_ROW,
        "next_run_at_ts": 0.0,
        "next_run_at_iso": "1970-01-01T00:00:00+00:00",
        "error": None,
    }


# --- the refusal of a schedule's last fire ----------------------------------

_REFUSAL = ScheduleRowError(
    message="the schedule door's identity cannot be bound: it names no key", at_iso="2026-02-01T00:00:00+00:00"
)


async def test_a_refused_fire_is_the_row_error_until_a_fire_clears_it(stub_app, tools):
    redis = FakeRedis(
        hashes={"redbeat:job": {"definition": _definition("job"), "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    stub_app.clients.client = redis
    store = schedule_store.CeleryScheduleStore()

    assert await store.set_fire_error("job", _REFUSAL) is True
    (row,) = await tools.backend_list_schedules()
    assert row["error"] == _REFUSAL.model_dump(mode="json")

    assert await store.set_fire_error("job", None) is True
    assert (await tools.backend_get_schedule("job"))["error"] is None


async def test_a_fire_error_of_an_entry_not_stored_writes_nothing(stub_app):
    redis = FakeRedis()
    stub_app.clients.client = redis
    store = schedule_store.CeleryScheduleStore()
    assert await store.set_fire_error("gone", _REFUSAL) is False
    assert await store.set_fire_error("gone", None) is False
    assert redis.hashes == {}


async def test_a_definition_without_its_enabled_flag_raises_naming_the_entry(stub_app, tools):
    definition = json.dumps(
        {
            "name": "job",
            "task": "celery.tool_execution",
            "kwargs": {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo"},
            "schedule": _INTERVAL_5,
        }
    )
    stub_app.clients.client = FakeRedis(
        hashes={"redbeat:job": {"definition": definition, "ownership": SCHEDULE_OWNERSHIP_JSON}},
        zset={"redbeat:job": 55.0},
    )
    with pytest.raises(ValueError, match="RedBeat entry 'redbeat:job' carries no boolean 'enabled' flag"):
        await tools.backend_get_schedule("job")
