"""The twelve schedule tools the kit registers over a backend's schedule store: arguments, replies and ownership."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    SCHEDULE_KIND,
    CrontabCadence,
    IntervalCadence,
    ScheduleOwnership,
    ScheduleRowError,
    UnsupportedScheduleError,
)
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.ownership import (
    ExistenceQuery,
    KindNoun,
    LockRecords,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnerRewrite,
    OwnershipLevel,
    RecordDisabledError,
    RecordOutOfReachError,
    RemovedRecords,
    UnknownShareeError,
)
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SESSION_KIND

from tai42_kit.backend import SCHEDULE_TOOLS, UnsupportedBackendTool, register_schedule_tools, worker_fire
from tai42_kit.backend.schedule_tools import NO_CHANGES, split_fired_target
from tai42_kit.utils.lc.signature_util import resolved_type_hints
from tai42_kit.utils.schedule_export import DirectScheduleExportError, platform_schedule_export
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
    ReservedScheduleKeyError,
    platform_schedule_write,
)

from .surface_fakes import ACTING, OWNER, OWNERSHIP, TOOL_ARG, FakeStore, SurfaceApp, SurfaceTools, surface_settings

#: A kind whose records serve tools.
_MACROS = OwnedKind(
    level=OwnershipLevel.TEAM, key="macros", feature="macros", noun=KindNoun(one="macro", many="macros")
)


@pytest.fixture
def app() -> Iterator[SurfaceApp]:
    surface = SurfaceApp()
    with tai42_app.bound(surface):
        yield surface


def _register(store: FakeStore, app: SurfaceApp) -> SurfaceTools:
    register_schedule_tools(store, surface_settings, "fake", OWNER)
    return app.tools


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def tools(store: FakeStore, app: SurfaceApp, monkeypatch: pytest.MonkeyPatch) -> SurfaceTools:
    monkeypatch.setattr(worker_fire._FIRE_STORE, "store", None)
    return _register(store, app)


def test_the_thirteen_tools_are_registered_as_the_owning_backends_tagged_backend(tools: SurfaceTools) -> None:
    assert set(tools.registered) == set(SCHEDULE_TOOLS)
    for name, registered in tools.registered.items():
        assert registered.tags == {"backend"}, name
        assert registered.module == OWNER, name
        # The annotations are evaluated, so they resolve in the module the tool names.
        resolved_type_hints(registered.func)


async def test_list_replies_a_row_per_schedule_without_its_arguments(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1", text="hi")
    store.schedules["s1"] = store.schedules["s1"].model_copy(
        update={"error": ScheduleRowError(message="probe failed", at_iso="2026-01-01T00:00:00+00:00")}
    )
    assert await tools["backend_list_schedules"]() == [
        {
            "name": "s1",
            "target_kind": "tool",
            "target_name": "sample_tool",
            "cadence": {"kind": "interval", "every": 60.0, "relative": False},
            "paused": False,
            "enabled": True,
            "owner": "alice",
            "visibility": "private",
            "shared_with": None,
            "runs_as": None,
            "runs_as_fingerprint": None,
            "transferred_by": None,
            "transferred_at": None,
            "next_run_at_ts": 100.0,
            "next_run_at_iso": "1970-01-01T00:01:40+00:00",
            "error": {"message": "probe failed", "at_iso": "2026-01-01T00:00:00+00:00"},
        }
    ]


async def test_list_is_ordered_by_name_whatever_order_the_store_answers_in(
    tools: SurfaceTools, store: FakeStore
) -> None:
    for name in ("c", "a", "b"):
        store.seed(name, paused=name == "a")
    assert [row["name"] for row in await tools["backend_list_schedules"]()] == ["a", "b", "c"]


async def test_a_listed_row_names_the_key_its_schedule_runs_as(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    store.schedules["s1"].kwargs.update({SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"})
    (row,) = await tools["backend_list_schedules"]()
    assert (row["runs_as"], row["runs_as_fingerprint"]) == ("key-1", "fp-1")


async def test_get_replies_the_detail_with_the_kwargs_less_the_tool_name(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1", text="hi")
    detail = await tools["backend_get_schedule"]("s1")
    assert (detail["target_kind"], detail["target_name"]) == ("tool", "sample_tool")
    assert detail["args"] == [1]
    assert detail["kwargs"] == {"text": "hi"}
    assert detail["next_run_at_iso"] == "1970-01-01T00:01:40+00:00"
    assert await tools["backend_get_schedule"]("nope") == {"status": "not_found", "name": "nope"}


@pytest.mark.parametrize("left_out", [TOOL_ARG, SCHEDULE_TARGET_KIND_ARG])
async def test_a_stored_schedule_without_its_target_raises(
    tools: SurfaceTools, store: FakeStore, left_out: str
) -> None:
    store.seed("s1")
    del store.schedules["s1"].kwargs[left_out]
    with pytest.raises(ValueError, match="it was not created through this backend's schedule door"):
        await tools["backend_list_schedules"]()


def test_the_store_the_tools_read_records_a_refused_fire(tools: SurfaceTools, store: FakeStore) -> None:
    assert worker_fire._FIRE_STORE.store is store


def test_split_fired_target_leaves_out_what_the_writer_derives_and_the_kwargs_untouched() -> None:
    kwargs = {TOOL_ARG: "s-1", SCHEDULE_DOOR_ARG: "s1", SCHEDULE_TARGET_KIND_ARG: "session", "a": 1}
    assert split_fired_target("s1", kwargs, TOOL_ARG) == ("session", "s-1", {"a": 1})
    assert kwargs == {TOOL_ARG: "s-1", SCHEDULE_DOOR_ARG: "s1", SCHEDULE_TARGET_KIND_ARG: "session", "a": 1}


async def test_a_listed_row_carries_the_refusal_of_the_schedule_s_last_fire(
    tools: SurfaceTools, store: FakeStore
) -> None:
    store.seed("s1")
    refusal = ScheduleRowError(message="the schedule door's identity cannot be bound: it names no key", at_iso="t")
    await store.set_fire_error("s1", refusal)
    (row,) = await tools["backend_list_schedules"]()
    assert row["error"] == refusal.model_dump(mode="json")


async def test_update_of_a_new_cadence_replies_both_cadences(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    reply = await tools["backend_update_schedule"]("s1", new_schedule="0 9 * * 1")
    assert reply == {
        "status": "updated",
        "name": "s1",
        "previous_schedule": {"kind": "interval", "every": 60.0, "relative": False},
        "new_schedule": {
            "kind": "crontab",
            "minute": "0",
            "hour": "9",
            "day_of_month": "*",
            "month_of_year": "*",
            "day_of_week": "1",
        },
        "next_run_at_ts": 500.0,
        "next_run_at_iso": "1970-01-01T00:08:20+00:00",
    }
    assert store.schedules["s1"].cadence == CrontabCadence(minute="0", hour="9", day_of_week="1")


async def test_update_next_run_in_ms_wins_over_next_run_at_ts(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    reply = await tools["backend_update_schedule"]("s1", next_run_in_ms=5000, next_run_at_ts=1.0)
    assert reply["next_run_at_ts"] == pytest.approx(datetime.now(UTC).timestamp() + 5, abs=5)
    assert store.schedules["s1"].cadence == IntervalCadence(every=60)


async def test_update_next_run_at_ts_alone_moves_the_next_run(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    reply = await tools["backend_update_schedule"]("s1", next_run_at_ts=2_000_000_000.0)
    assert reply["next_run_at_ts"] == 2_000_000_000.0


@pytest.mark.parametrize(
    "change",
    [
        {"next_run_at_ts": float("nan")},
        {"next_run_at_ts": float("inf")},
        {"next_run_at_ts": 1e17},
        {"next_run_at_ts": 1_797_949_106_000},
        {"next_run_at_ts": -1.0},
        {"next_run_in_ms": 10**20},
        {"next_run_in_ms": -(10**14)},
        {"new_schedule": 60, "next_run_at_ts": 1e17},
    ],
    ids=["nan", "inf", "huge", "milliseconds", "before-1970", "ms-huge", "ms-before-1970", "with-cadence"],
)
async def test_update_refuses_a_next_run_that_is_no_date_keeping_the_schedule(
    tools: SurfaceTools, store: FakeStore, change: dict[str, Any]
) -> None:
    before = store.seed("s1")
    with pytest.raises(UnsupportedScheduleError, match="in the years 1970 to 9999"):
        await tools["backend_update_schedule"]("s1", **change)
    assert store.schedules["s1"] == before


async def test_update_refuses_an_interval_whose_first_run_is_no_date_keeping_the_schedule(
    tools: SurfaceTools, store: FakeStore
) -> None:
    before = store.seed("s1")
    with pytest.raises(UnsupportedScheduleError, match=r"^an interval's first run .* an interval of 1000000000000\.0 "):
        await tools["backend_update_schedule"]("s1", new_schedule=1e12)
    assert store.schedules["s1"] == before


@pytest.mark.parametrize(
    ("new_schedule", "key"),
    [
        ({"type": "crontab", "expr": "0 9 * * *"}, "expr"),
        ({"type": "interval", "every": 5, "unit": "hours"}, "unit"),
    ],
)
async def test_update_refuses_a_misspelled_cadence_key_keeping_the_schedule(
    tools: SurfaceTools, store: FakeStore, new_schedule: dict[str, object], key: str
) -> None:
    before = store.seed("s1")
    with pytest.raises(ValueError, match=rf"schedule key '{key}'"):
        await tools["backend_update_schedule"]("s1", new_schedule=new_schedule)
    assert store.schedules["s1"] == before


async def test_update_takes_the_first_and_the_last_second_a_next_run_can_be(
    tools: SurfaceTools, store: FakeStore
) -> None:
    store.seed("s1")
    for next_run in (0.0, 253_402_300_799.0):
        assert (await tools["backend_update_schedule"]("s1", next_run_at_ts=next_run))["next_run_at_ts"] == next_run


async def test_update_without_a_change_is_skipped(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    assert await tools["backend_update_schedule"]("s1") == {"status": "skipped", "name": "s1", "message": NO_CHANGES}


async def test_update_of_an_unknown_schedule_is_not_found(tools: SurfaceTools) -> None:
    assert await tools["backend_update_schedule"]("nope", new_schedule=30) == {"status": "not_found", "name": "nope"}


@pytest.mark.parametrize("flag", ["vanish_on_update", "vanish_after_update"])
async def test_update_of_a_schedule_deleted_meanwhile_is_not_found(
    tools: SurfaceTools, store: FakeStore, flag: str
) -> None:
    store.seed("s1")
    setattr(store, flag, True)
    assert await tools["backend_update_schedule"]("s1", new_schedule=30) == {"status": "not_found", "name": "s1"}


async def test_update_to_a_relative_interval_the_store_does_not_honour_is_refused(
    tools: SurfaceTools, store: FakeStore
) -> None:
    store.seed("s1")
    with pytest.raises(UnsupportedScheduleError, match="cannot fire this cadence: relative interval schedules"):
        await tools["backend_update_schedule"]("s1", new_schedule={"kind": "interval", "every": 30, "relative": True})
    assert store.schedules["s1"].cadence == IntervalCadence(every=60)


async def test_pause_and_resume_write_the_flag(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1", paused=True)
    assert await tools["backend_resume_schedule"]("s1") == {"status": "resumed", "name": "s1"}
    assert store.schedules["s1"].paused is False
    assert await tools["backend_pause_schedule"]("s1") == {"status": "paused", "name": "s1"}
    assert store.schedules["s1"].paused is True
    assert await tools["backend_resume_schedule"]("nope") == {"status": "not_found", "name": "nope"}
    assert await tools["backend_pause_schedule"]("nope") == {"status": "not_found", "name": "nope"}


async def test_a_store_holding_no_paused_schedule_resumes_without_a_write_and_refuses_a_pause(app: SurfaceApp) -> None:
    store = FakeStore(holds_paused=False)
    tools = _register(store, app)
    store.seed("s1")
    assert await tools["backend_resume_schedule"]("s1") == {"status": "resumed", "name": "s1"}
    assert await tools["backend_resume_schedule"]("nope") == {"status": "not_found", "name": "nope"}
    with pytest.raises(UnsupportedBackendTool, match=r"backend 'fake' does not support backend_pause_schedule$"):
        await tools["backend_pause_schedule"]("s1")
    assert store.schedules["s1"].paused is False


async def test_run_now_exists_and_delete(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1")
    assert await tools["backend_run_schedule_now"]("s1") == {"status": "queued", "name": "s1"}
    assert store.ran == ["s1"]
    assert await tools["backend_run_schedule_now"]("nope") == {"status": "not_found", "name": "nope"}
    assert await tools["backend_schedule_exists"]("s1") is True
    assert await tools["backend_delete_schedule"]("s1") == {"status": "deleted", "name": "s1"}
    assert await tools["backend_schedule_exists"]("s1") is False
    assert await tools["backend_delete_schedule"]("s1") == {"status": "not_found", "name": "s1"}


@pytest.fixture
def platform_write() -> Iterator[None]:
    """The import dispatched inside the platform's own schedule write, as the backup restore enters it."""
    with platform_schedule_write():
        yield


@pytest.fixture
def platform_export() -> Iterator[None]:
    """The export dispatched inside the platform's own export, as the backup export enters it."""
    with platform_schedule_export():
        yield


async def test_an_export_outside_the_platform_s_export_is_refused(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("s1", text="hi")
    with pytest.raises(DirectScheduleExportError, match="dispatched directly"):
        await tools["backend_export_schedules"]()


async def test_export_is_ordered_by_name_whatever_order_the_store_answers_in(
    tools: SurfaceTools, store: FakeStore, platform_export: None
) -> None:
    for name in ("c", "a", "b"):
        store.seed(name, paused=name == "a")
    assert [record["name"] for record in await tools["backend_export_schedules"]()] == ["a", "b", "c"]


async def test_export_replies_records_import_takes_back(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("s1", text="hi")
    exported = await tools["backend_export_schedules"]()
    assert exported == [
        {
            "name": "s1",
            "target_kind": "tool",
            "target_name": "sample_tool",
            "args": [1],
            "kwargs": {"text": "hi"},
            "cadence": {"kind": "interval", "every": 60.0, "relative": False},
            "paused": False,
            "ownership": OWNERSHIP.model_dump(mode="json"),
        }
    ]
    store.schedules.clear()
    report = await tools["backend_import_schedules"](exported)
    assert report == {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": []}
    assert store.schedules["s1"].kwargs == {TOOL_ARG: "sample_tool", SCHEDULE_TARGET_KIND_ARG: "tool", "text": "hi"}


async def test_import_skips_or_overwrites_an_existing_name(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("s1")
    (record,) = await tools["backend_export_schedules"]()
    skipped = await tools["backend_import_schedules"]([record])
    assert skipped == {"created": 0, "updated": 0, "skipped": 0, "skipped_existing": [0], "errors": []}
    assert store.writes == []
    overwritten = await tools["backend_import_schedules"]([record], "overwrite")
    assert overwritten == {"created": 0, "updated": 1, "skipped": 0, "skipped_existing": [], "errors": []}


async def test_import_reports_each_bad_record_and_imports_the_rest(
    tools: SurfaceTools, store: FakeStore, platform_write: None
) -> None:
    good = {
        "name": "ok",
        "target_kind": "tool",
        "target_name": "t",
        "cadence": {"kind": "interval", "every": 60},
        "paused": False,
        "ownership": OWNERSHIP.model_dump(mode="json"),
    }
    relative = {**good, "name": "rel", "cadence": {"kind": "interval", "every": 60, "relative": True}}
    store.fail_write = "boom"
    failing = {**good, "name": "boom"}
    store.refused_name = "my schedule"
    unnameable = {**good, "name": "my schedule"}
    report = await tools["backend_import_schedules"](
        ["not-a-dict", {"name": "bad"}, relative, failing, unnameable, good]
    )
    assert report["created"] == 1
    assert [(row["index"], row["name"]) for row in report["errors"]] == [
        (0, None),
        (1, "bad"),
        (2, "rel"),
        (3, "boom"),
        (4, "my schedule"),
    ]
    assert "write of boom failed" in report["errors"][3]["error"]
    assert (
        "the fake backend cannot hold a schedule named 'my schedule': a name holds no space"
        in report["errors"][4]["error"]
    )
    assert list(store.schedules) == ["ok"]


async def test_import_refuses_a_paused_record_on_a_store_holding_none(app: SurfaceApp, platform_write: None) -> None:
    store = FakeStore(holds_paused=False)
    tools = _register(store, app)
    record = {
        "name": "off",
        "target_kind": "tool",
        "target_name": "t",
        "cadence": {"kind": "interval", "every": 60},
        "paused": True,
        "ownership": OWNERSHIP.model_dump(mode="json"),
    }
    report = await tools["backend_import_schedules"]([record])
    assert report["skipped"] == 1
    assert report["errors"] == [
        {
            "index": 0,
            "name": "off",
            "error": "schedule 'off' has paused=True; the fake backend has no paused-schedule "
            "representation, so it was not created as an active schedule",
        }
    ]
    assert store.writes == []


_BOBS_DISABLED = ScheduleOwnership(owner="bob", visibility="private", enabled=False, shared_with=None)


async def test_an_import_outside_the_platform_s_schedule_write_is_refused_and_writes_nothing(
    tools: SurfaceTools, store: FakeStore, platform_export: None
) -> None:
    store.seed("s1")
    (record,) = await tools["backend_export_schedules"]()
    store.schedules.clear()
    with pytest.raises(ReservedScheduleKeyError, match="not the platform's own schedule write"):
        await tools["backend_import_schedules"]([record], "overwrite")
    assert store.writes == []
    assert store.schedules == {}


async def test_the_import_writes_the_ownership_and_runs_as_pair_it_was_given(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("bobs", ownership=_BOBS_DISABLED)
    (record,) = await tools["backend_export_schedules"]()
    record["kwargs"] = {**record["kwargs"], SCHEDULE_RUNS_AS_ARG: "bobs-key", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp"}
    report = await tools["backend_import_schedules"]([record], "overwrite")
    assert report["updated"] == 1
    assert report["errors"] == []
    stored = store.schedules["bobs"]
    assert stored.ownership == _BOBS_DISABLED
    assert stored.ownership.owner != ACTING
    assert stored.kwargs[SCHEDULE_RUNS_AS_ARG] == "bobs-key"
    assert stored.kwargs[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] == "fp"


async def test_a_row_whose_runs_as_pair_the_check_cannot_read_is_an_error_row(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("s1")
    (record,) = await tools["backend_export_schedules"]()
    store.schedules.clear()
    lone = {**record, "kwargs": {**record["kwargs"], SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp"}}
    report = await tools["backend_import_schedules"]([lone])
    assert report["created"] == 0
    assert [(row["index"], row["name"]) for row in report["errors"]] == [(0, "s1")]
    assert "runs_as_fingerprint is present exactly where runs_as is" in report["errors"][0]["error"]
    assert store.writes == []
    assert store.schedules == {}


async def test_import_writes_each_records_arguments_as_json_data(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("s1")
    (record,) = await tools["backend_export_schedules"]()
    store.schedules.clear()
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    record = {**record, "args": [at], "kwargs": {**record["kwargs"], "window": IntervalCadence(every=5)}}
    report = await tools["backend_import_schedules"]([record])
    assert report["created"] == 1
    (written,) = store.writes
    assert written.args == ["2026-01-02T03:04:05Z"]
    assert written.kwargs["window"] == {"kind": "interval", "every": 5.0, "relative": False}


async def test_import_refuses_a_record_whose_argument_has_no_faithful_json_form(
    tools: SurfaceTools, store: FakeStore, platform_write: None, platform_export: None
) -> None:
    store.seed("s1")
    (record,) = await tools["backend_export_schedules"]()
    store.schedules.clear()
    record = {**record, "kwargs": {**record["kwargs"], "token": SecretStr("plain-value")}}
    report = await tools["backend_import_schedules"]([record])
    (error,) = report["errors"]
    assert error["name"] == "s1"
    assert "JobArgumentError" in error["error"]
    assert "'token'" in error["error"]
    assert "plain-value" not in error["error"]
    assert store.writes == []


# -- ownership: every tool that names a schedule asks the one check ------------------------------

_BOBS = ScheduleOwnership(owner="bob", visibility="private", enabled=True, shared_with=None)
_SHARED_WITH_ALICE = ScheduleOwnership(owner="bob", visibility="shared", enabled=True, shared_with=["alice"])


async def test_the_list_answers_the_caller_s_reach(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("mine")
    store.seed("bobs", ownership=_BOBS)
    store.seed("shared", ownership=_SHARED_WITH_ALICE)
    store.seed("shared-off", ownership=_SHARED_WITH_ALICE.model_copy(update={"enabled": False}))
    store.seed("everyone", ownership=_BOBS.model_copy(update={"visibility": "shared", "shared_with": "*"}))
    assert [row["name"] for row in await tools["backend_list_schedules"]()] == ["everyone", "mine", "shared"]


async def test_another_s_private_schedule_answers_as_one_not_stored(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("bobs", ownership=_BOBS)
    for tool, args in (
        ("backend_get_schedule", ()),
        ("backend_update_schedule", (60,)),
        ("backend_pause_schedule", ()),
        ("backend_resume_schedule", ()),
        ("backend_run_schedule_now", ()),
        ("backend_delete_schedule", ()),
        ("backend_unshare_schedule", ()),
    ):
        assert await tools[tool]("bobs", *args) == {"status": "not_found", "name": "bobs"}, tool
    assert await tools["backend_share_schedule"]("bobs", "*") == {"status": "not_found", "name": "bobs"}
    assert await tools["backend_schedule_exists"]("bobs") is False
    assert "bobs" in store.schedules


async def test_a_sharee_reads_and_runs_a_shared_schedule_and_writes_none(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("shared", ownership=_SHARED_WITH_ALICE)
    assert (await tools["backend_get_schedule"]("shared"))["owner"] == "bob"
    assert await tools["backend_run_schedule_now"]("shared") == {"status": "queued", "name": "shared"}
    assert await tools["backend_delete_schedule"]("shared") == {"status": "not_found", "name": "shared"}
    assert await tools["backend_pause_schedule"]("shared") == {"status": "not_found", "name": "shared"}
    assert "shared" in store.schedules


async def test_a_disabled_schedule_refuses_its_run_now_and_a_sharee_s_read(
    tools: SurfaceTools, store: FakeStore
) -> None:
    store.seed("mine-off", ownership=OWNERSHIP.model_copy(update={"enabled": False}))
    store.seed("shared-off", ownership=_SHARED_WITH_ALICE.model_copy(update={"enabled": False}))
    with pytest.raises(RecordDisabledError, match=r"^schedule mine-off is disabled$"):
        await tools["backend_run_schedule_now"]("mine-off")
    assert store.ran == []
    assert (await tools["backend_get_schedule"]("mine-off"))["enabled"] is False
    with pytest.raises(RecordDisabledError, match=r"^schedule shared-off is disabled$"):
        await tools["backend_get_schedule"]("shared-off")


async def test_the_owner_s_writes_hold_the_owner_s_standing(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("mine")
    await tools["backend_update_schedule"]("mine", 30)
    await tools["backend_pause_schedule"]("mine")
    await tools["backend_resume_schedule"]("mine")
    await tools["backend_share_schedule"]("mine", ["bob"])
    await tools["backend_unshare_schedule"]("mine")
    await tools["backend_delete_schedule"]("mine")
    assert app.ownership.writes == ["alice"] * 6


async def test_share_and_unshare_write_the_sharing_alone(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("mine", text="hi")
    shared = await tools["backend_share_schedule"]("mine", ["bob", "carol"])
    assert shared == {"status": "shared", "name": "mine", "shared_with": ["bob", "carol"]}
    assert store.schedules["mine"].ownership == OWNERSHIP.model_copy(
        update={"visibility": "shared", "shared_with": ["bob", "carol"]}
    )
    assert await tools["backend_share_schedule"]("mine", "*") == {
        "status": "shared",
        "name": "mine",
        "shared_with": "*",
    }
    assert await tools["backend_unshare_schedule"]("mine") == {"status": "private", "name": "mine", "shared_with": None}
    assert store.schedules["mine"].ownership == OWNERSHIP
    assert store.schedules["mine"].kwargs == {TOOL_ARG: "sample_tool", SCHEDULE_TARGET_KIND_ARG: "tool", "text": "hi"}
    assert store.writes == []


async def test_a_share_asks_whom_it_names_and_a_refused_one_shares_nothing(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("mine")
    await tools["backend_share_schedule"]("mine", ["bob"])
    await tools["backend_unshare_schedule"]("mine")
    assert app.ownership.shares == [["bob"], None]

    app.ownership.share_refusal = UnknownShareeError("bbo")
    with pytest.raises(UnknownShareeError, match=r"^principal bbo does not exist$"):
        await tools["backend_share_schedule"]("mine", ["bbo"])
    assert store.schedules["mine"].ownership == OWNERSHIP


async def test_a_share_keeps_the_key_the_schedule_runs_as(tools: SurfaceTools, store: FakeStore) -> None:
    pair: dict[str, Any] = {SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"}
    kept = store.seed("mine", **pair).kwargs
    await tools["backend_share_schedule"]("mine", ["bob"])
    assert store.schedules["mine"].kwargs == kept


async def test_a_delete_lets_the_media_of_the_stored_input_go(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("plain")
    store.seed("wordless", backend_schedule_input={"text": "hi", "attachments": []})
    store.seed("nightly", backend_schedule_input={"text": "hi", "attachments": ["m1", "m2"]})
    for name in ("plain", "wordless", "nightly"):
        assert await tools["backend_delete_schedule"](name) == {"status": "deleted", "name": name}
    assert store.schedules == {}
    assert app.media.let_go == [("schedule", "nightly", ["m1", "m2"], [], "let go")]


async def test_a_delete_reads_its_schedule_once(tools: SurfaceTools, store: FakeStore) -> None:
    store.seed("digest", backend_schedule_input={"text": "hi", "attachments": ["m1"]})
    assert await tools["backend_delete_schedule"]("digest") == {"status": "deleted", "name": "digest"}
    assert store.reads == ["digest"]


async def test_a_delete_that_fails_keeps_the_media(tools: SurfaceTools, store: FakeStore, app: SurfaceApp) -> None:
    store.seed("nightly", backend_schedule_input={"text": "hi", "attachments": ["m1"]})
    store.fail_delete = "nightly"
    with pytest.raises(RuntimeError, match=r"^delete of nightly failed$"):
        await tools["backend_delete_schedule"]("nightly")
    assert app.media.let_go == [("schedule", "nightly", ["m1"], [], "kept")]


def test_the_tools_register_the_schedule_kind_over_the_store(tools: SurfaceTools, app: SurfaceApp) -> None:
    (registration,) = app.ownership.registered
    assert registration.kind is SCHEDULE_KIND
    assert registration.share_route == "/api/schedules/{schedule_name}/share"


async def test_the_registration_removes_the_named_schedules_of_one_owner_with_their_media(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("mine")
    store.seed("bobs", ownership=_BOBS)
    store.seed("bobs-new", ownership=_BOBS)
    store.seed("bobs-digest", ownership=_BOBS, backend_schedule_input={"text": "hi", "attachments": ["m1"]})
    (registration,) = app.ownership.registered
    assert registration.remove_with_owner is not None
    names = ["bobs", "bobs-digest", "mine"]
    assert list(await registration.remove_with_owner("bob", names)) == ["bobs", "bobs-digest"]
    assert set(store.schedules) == {"mine", "bobs-new"}
    assert app.media.let_go == [("schedule", "bobs-digest", ["m1"], [], "let go")]
    assert list(await registration.remove_with_owner("bob", names)) == ["bobs", "bobs-digest"]


async def _no_lock(_names: Collection[str]) -> None:
    return None


def _told(app: SurfaceApp, lock: LockRecords = _no_lock) -> Callable[[RemovedRecords], Awaitable[None]]:
    (registration,) = app.ownership.registered
    told = registration.told
    assert told is not None
    return lambda removed: told(removed, lock)


@pytest.mark.parametrize(
    ("target_kind", "target_name", "removed"),
    [
        ("agent", "helper", RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("other", "helper"))),
        ("session", "s-1", RemovedRecords(kind=SESSION_KIND, names=("s-1",))),
        ("tool", "greet_later", RemovedRecords(kind=_MACROS, names=("greet",), served_names=("greet", "greet_later"))),
    ],
    ids=["agent", "session", "tool"],
)
async def test_a_schedule_naming_a_removed_thing_is_paused_with_its_words_on_the_row(
    tools: SurfaceTools,
    store: FakeStore,
    app: SurfaceApp,
    target_kind: ConversationTargetKind,
    target_name: str,
    removed: RemovedRecords,
) -> None:
    store.seed("names-it", target_kind=target_kind, target_name=target_name, ownership=_BOBS)
    store.seed("names-another", target_kind=target_kind, target_name="still-there")
    other_kind: ConversationTargetKind = "agent" if target_kind == "tool" else "tool"
    store.seed("names-its-namesake", target_kind=other_kind, target_name=target_name)

    await _told(app)(removed)

    paused = store.schedules.pop("names-it")
    assert paused.paused is True
    assert paused.error is not None
    assert paused.error.message == f"{target_kind} {target_name} does not exist (deleted)"
    assert paused.error.at_iso is not None
    assert [(row.paused, row.error) for row in store.schedules.values()] == [(False, None), (False, None)]


async def test_a_tool_s_schedule_is_told_by_the_names_served_and_not_by_the_record_s(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("nightly", target_name="greet")
    await _told(app)(RemovedRecords(kind=_MACROS, names=("greet",)))
    assert (store.schedules["nightly"].paused, store.schedules["nightly"].error) == (False, None)


async def test_a_store_holding_no_paused_schedule_records_the_removed_thing_s_words_alone(app: SurfaceApp) -> None:
    store = FakeStore(holds_paused=False)
    _register(store, app)
    store.seed("nightly", target_kind="agent", target_name="helper")

    await _told(app)(RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("helper",)))

    row = store.schedules["nightly"]
    assert row.paused is False
    assert row.error is not None
    assert row.error.message == "agent helper does not exist (deleted)"


async def test_the_schedules_naming_a_removed_thing_are_locked_before_any_is_written(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    for name in ("a", "b"):
        store.seed(name, target_kind="agent", target_name="helper")
    store.seed("c", target_kind="agent", target_name="still-there")
    locked: list[tuple[list[str], list[bool]]] = []

    async def lock(names: Collection[str]) -> None:
        locked.append((list(names), [row.paused for row in store.schedules.values()]))

    await _told(app, lock)(RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("helper",)))
    await _told(app, lock)(RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("unnamed",)))

    assert locked == [(["a", "b"], [False, False, False])]
    assert [row.paused for row in store.schedules.values()] == [True, True, False]


async def test_a_schedule_edited_or_deleted_before_its_lock_is_left_as_it_is(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    for name in ("deleted", "mended", "unchanged"):
        store.seed(name, target_kind="agent", target_name="helper")

    async def written_meanwhile(_names: Collection[str]) -> None:
        store.seed("mended", target_kind="agent", target_name="still-there")
        await store.delete("deleted")

    await _told(app, written_meanwhile)(RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("helper",)))

    rows = {name: (row.paused, row.error and row.error.message) for name, row in store.schedules.items()}
    assert rows == {"mended": (False, None), "unchanged": (True, "agent helper does not exist (deleted)")}
    assert store.fire_error_writes == ["unchanged"]


async def _held(registration: OwnedKindRegistration, name: str) -> OwnedRecord:
    return dict(await registration.records_named([name]))[name]


async def test_a_change_of_owner_empties_the_key_the_schedule_runs_as_and_an_enable_keeps_it(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    pair: dict[str, Any] = {SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"}
    keyed = store.seed("nightly", text="hi", **pair)
    (registration,) = app.ownership.registered
    await registration.write_enabled("nightly", await _held(registration, "nightly"), False)
    assert store.schedules["nightly"].kwargs == keyed.kwargs

    moved_at = datetime(2026, 1, 1, tzinfo=UTC)
    await registration.rewrite_owner(
        OwnerRewrite(name="nightly", owner="carol", transferred_by="root", transferred_at=moved_at),
        await _held(registration, "nightly"),
    )
    moved = store.schedules["nightly"]
    assert moved.ownership.owner == "carol"
    assert moved.kwargs == {key: value for key, value in keyed.kwargs.items() if key not in pair}


async def test_the_registration_lists_rewrites_and_enables_through_the_store(
    tools: SurfaceTools, store: FakeStore, app: SurfaceApp
) -> None:
    store.seed("mine")
    store.seed("bobs", ownership=_BOBS)
    (registration,) = app.ownership.registered
    assert [row.name for row in await registration.list_by_owner("bob")] == ["bobs"]
    page = await registration.list_for_existence(ExistenceQuery(caller="carol", owners=None, after_name=None, limit=5))
    assert [row.name for row in page] == ["bobs", "mine"]
    moved_at = datetime(2026, 1, 1, tzinfo=UTC)
    await registration.rewrite_owner(
        OwnerRewrite(name="bobs", owner="carol", transferred_by="root", transferred_at=moved_at),
        await _held(registration, "bobs"),
    )
    assert store.schedules["bobs"].ownership.owner == "carol"
    assert store.schedules["bobs"].ownership.transferred_by == "root"
    mine = await _held(registration, "mine")
    await registration.write_enabled("mine", mine, False)
    assert store.schedules["mine"].ownership.enabled is False
    with pytest.raises(RecordOutOfReachError):
        await registration.write_enabled("gone", mine, True)


_INPUT_STAMP = {"backend_schedule_input": {"text": "the nightly digest", "attachments": []}}


async def test_the_write_of_a_schedule_at_a_session_stores_its_target_and_its_stamps(
    tools: SurfaceTools, store: FakeStore, platform_write: None
) -> None:
    await tools["backend_write_input_schedule"](
        "nightly", "session", "s-1", {"kind": "interval", "every": 60}, _INPUT_STAMP
    )
    (written,) = store.writes
    assert (written.target_kind, written.target_name, written.kwargs) == ("session", "s-1", _INPUT_STAMP)
    assert written.ownership.owner == "alice"
    (row,) = await tools["backend_list_schedules"]()
    assert (row["target_kind"], row["target_name"]) == ("session", "s-1")
    detail = await tools["backend_get_schedule"]("nightly")
    assert detail["kwargs"] == _INPUT_STAMP


@pytest.mark.parametrize(
    ("name", "cadence", "refusal"),
    [
        ("my schedule", {"kind": "interval", "every": 60}, "cannot hold a schedule named 'my schedule'"),
        ("nightly", {"kind": "interval", "every": 60, "relative": True}, "cannot fire this cadence"),
    ],
    ids=["name", "cadence"],
)
async def test_the_write_of_a_schedule_at_a_session_the_store_cannot_represent_is_refused(
    tools: SurfaceTools, store: FakeStore, platform_write: None, name: str, cadence: dict[str, object], refusal: str
) -> None:
    store.refused_name = "my schedule"
    with pytest.raises(UnsupportedScheduleError, match=f"the fake backend {refusal}"):
        await tools["backend_write_input_schedule"](name, "session", "s-1", cadence, _INPUT_STAMP)
    assert store.writes == []


async def test_the_write_of_a_schedule_at_an_agent_outside_the_platform_s_write_is_refused(
    tools: SurfaceTools, store: FakeStore
) -> None:
    with pytest.raises(ReservedScheduleKeyError, match="not the platform's own schedule write"):
        await tools["backend_write_input_schedule"](
            "nightly", "agent", "helper", {"kind": "interval", "every": 60}, _INPUT_STAMP
        )
    assert store.writes == []
