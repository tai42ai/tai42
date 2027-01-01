"""A published app brought up for the request that asks for it, over a sandbox provider whose commands run here."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpcore
import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_contract.sandbox import SandboxError, SandboxSession, SandboxSessionInfo
from tai42_kit.process_existence import process_group_exists
from tai42_kit.sandbox.port_stream import PortClosedError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import STAYS_CLEAR_S, poll_until, wait_reached

from tai42_skeleton.publications import app_runtime
from tai42_skeleton.publications.app_lanes import workspace_key
from tai42_skeleton.publications.app_process import START_PID_PATH, end_start
from tai42_skeleton.publications.app_rows import AppRow, Lane, LaneHold, LaneHoldLostError, LastStart, StartOutcome
from tai42_skeleton.publications.app_runtime import (
    AppDidNotStartError,
    AppUnavailableError,
    AppUp,
    LaneVersion,
    app_up,
    app_up_again,
    lane_version,
)
from tai42_skeleton.publications.app_spec import app_session_spec

from .._fakes.host_run_sandbox import HostRunSession
from ._app_world import ENVIRONMENT, OTHER_ENVIRONMENT, AppWorld, app_world, page_of


@pytest.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, publications_pg: object, ledger_redis: object, open_reach: None, tmp_path: Path
) -> AsyncIterator[AppWorld]:
    async with app_world(monkeypatch, tmp_path) as made:
        yield made


def _start_timeout(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    monkeypatch.setenv("TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", str(seconds))
    reset_all_settings()


async def _sandboxes() -> list[SandboxSessionInfo]:
    return await tai42_app.sandboxes.require_sandbox().list_sessions()


async def _hold(world: AppWorld) -> LaneHold:
    hold = await world.rows.take_hold(world.record.document_id, "live")
    assert hold is not None
    return hold


def _group(world: AppWorld) -> int:
    return int((world.workspace() / START_PID_PATH).read_text())


@pytest.mark.parametrize(("lane", "key"), [("live", ""), ("test", "-test")])
async def test_the_first_request_creates_the_lane_s_sandbox_and_starts_its_version(
    world: AppWorld, lane: Lane, key: str, caplog: pytest.LogCaptureFixture
) -> None:
    app = await world.published("one", lane=lane, profile="small")

    with caplog.at_level(logging.INFO, logger=app_runtime.__name__):
        up = await app_up(app)

    assert await page_of(up) == "one"
    [info] = await _sandboxes()
    assert (info.workspace_key, info.state) == (f"publication-{world.record.document_id}{key}", "running")
    row = world.row(lane)
    assert row == AppRow(
        session=info.id,
        held_version=app.number,
        held_profile="small",
        started_at=row.started_at,
        start_outcome="ok",
        start_output=row.start_output,
    )
    assert [record.getMessage() for record in caplog.records if record.name == app_runtime.__name__] == [
        f"publications: the {lane} app of publication status, version {app.number} started"
    ]


@pytest.mark.parametrize("lane", ["live", "test"])
async def test_a_sandbox_asleep_is_woken_with_its_files_and_the_app_started_again(world: AppWorld, lane: Lane) -> None:
    app = await world.published("one", lane=lane)
    up = await app_up(app)
    await world.sandbox.sleep_session(up.session.id)
    (world.workspace(lane) / "site/page").write_text("kept")

    asleep = await app_up(app)
    with pytest.raises(httpcore.ConnectError, match="is asleep: its compute is not up"):
        await page_of(asleep)
    woken = await app_up_again(app, asleep)

    assert woken.session.id == up.session.id
    assert await page_of(woken) == "kept"
    assert world.starts(lane) == 2


async def test_a_request_during_the_create_waits_and_is_answered_by_the_same_start(world: AppWorld) -> None:
    app = await world.published("one")
    world.hold_creates()
    async with asyncio.TaskGroup() as group:
        first = group.create_task(app_up(app))
        await wait_reached(world.creating, "the create")
        second = group.create_task(app_up(app))
        assert not (await asyncio.wait([second], timeout=STAYS_CLEAR_S))[0]
        world.may_create.set()

    assert [await page_of(task.result()) for task in (first, second)] == ["one", "one"]
    assert world.starts() == 1
    assert len(world.sandbox.created_keys) == 1


async def _created_by_another(world: AppWorld, app: LaneVersion) -> SandboxSession:
    await world.sandbox.prepare_environment(app.environment)
    return await world.sandbox.create_session(await app_session_spec(app.record, app.body, app.settings, app.lane))


async def test_a_sandbox_another_caller_is_creating_is_waited_for(world: AppWorld) -> None:
    app = await world.published("one")
    world.hold_creates()
    async with asyncio.TaskGroup() as group:
        other = group.create_task(_created_by_another(world, app))
        await wait_reached(world.creating, "the other caller's create")
        asked = group.create_task(app_up(app))
        assert not (await asyncio.wait([asked], timeout=STAYS_CLEAR_S))[0]
        world.may_create.set()

    assert await page_of(asked.result()) == "one"
    assert asked.result().session.id == other.result().id == world.row().session


async def test_a_create_refused_as_held_reads_the_sandbox_again(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await world.published("one")
    other = await _created_by_another(world, app)
    list_sessions = world.sandbox.list_sessions
    reads: list[int] = []

    async def nothing_at_first() -> list[SandboxSessionInfo]:
        reads.append(1)
        return [] if len(reads) == 1 else await list_sessions()

    monkeypatch.setattr(world.sandbox, "list_sessions", nothing_at_first)
    up = await app_up(app)

    assert (await page_of(up), up.session.id) == ("one", other.id)
    assert len(reads) > 1


async def test_a_new_version_replaces_the_folder_and_the_process_in_the_same_sandbox(world: AppWorld) -> None:
    up = await app_up(await world.published("one"))
    earlier = _group(world)
    (world.workspace() / "site/written").write_text("by the app")
    (world.workspace() / "data").write_text("by the app")

    later = await app_up(await world.published("two"))

    assert (await page_of(later), later.session.id) == ("two", up.session.id)
    assert not process_group_exists(earlier)
    assert sorted(path.name for path in (world.workspace() / "site").iterdir()) == ["page"]
    assert (world.workspace() / "data").read_text() == "by the app"
    assert len(world.sandbox.created_keys) == 1


async def test_a_version_of_another_folder_removes_the_held_one(world: AppWorld) -> None:
    await app_up(await world.published("one"))
    up = await app_up(await world.published("two", folder="pages"))
    assert await page_of(up) == "two"
    assert not (world.workspace() / "site").exists()


@pytest.mark.parametrize("lane", ["live", "test"])
async def test_a_version_of_another_store_is_filled_into_the_same_sandbox(world: AppWorld, lane: Lane) -> None:
    earlier = await world.published("one", lane=lane)
    up = await app_up(earlier)
    (world.workspace(lane) / "data").write_text("by the app")
    app = await world.published("two", lane=lane, store="store-2")
    assert app.body.store != earlier.body.store

    later = await app_up(app)

    assert (await page_of(later), later.session.id) == ("two", up.session.id)
    assert (world.row(lane).session, world.row(lane).held_version) == (up.session.id, app.number)
    assert (world.workspace(lane) / "data").read_text() == "by the app"
    assert [info.id for info in await _sandboxes()] == [up.session.id]
    assert len(world.sandbox.created_keys) == 1


async def test_a_version_held_and_up_is_answered_with_no_look_at_its_sandbox(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await world.published("one")
    first = await app_up(app)
    before = await first.session.info()

    async def looked_at(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an app that is up was looked at")

    with monkeypatch.context() as patched:
        for act in ("list_sessions", "session_info", "prepare_environment", "create_session"):
            patched.setattr(world.sandbox, act, looked_at)
        patched.setattr(world.sandbox, "_now", lambda: datetime.now(UTC) + timedelta(hours=1))
        second = await app_up(app)

    after = await world.sandbox.session_info(first.session.id)
    assert before.expires_at is not None
    assert after.expires_at is not None
    assert after.expires_at > before.expires_at
    assert (second.session.id, second.started_at) == (first.session.id, first.started_at)
    assert world.starts() == 1


@pytest.mark.parametrize("changed", [{"environment": OTHER_ENVIRONMENT}, {"profile": "small"}])
async def test_another_environment_or_profile_brings_the_compute_up_anew(
    world: AppWorld, changed: dict[str, Any]
) -> None:
    up = await app_up(await world.published("one"))
    app = await world.published("two", **changed)

    later = await app_up(app)

    assert (await page_of(later), later.session.id) == ("two", up.session.id)
    assert len(world.sandbox.created_keys) == 2
    info = await later.session.info()
    assert info.cache_key == app.environment.cache_key
    assert info.ttl_seconds == (60 if app.settings.sandbox_profile == "small" else 1800)
    assert world.row().held_profile == app.settings.sandbox_profile


async def test_a_profile_saved_for_the_held_version_brings_the_compute_up_and_fills_nothing(world: AppWorld) -> None:
    app = await world.published("one")
    await app_up(app)
    (world.workspace() / "site/page").write_text("kept")
    up = await app_up(replace(app, settings=PublicationSettings(sandbox_profile="small")))
    assert await page_of(up) == "kept"
    assert len(world.sandbox.created_keys) == 2


async def _closed(app: LaneVersion) -> AppUp:
    """The app up, its server ended since."""
    up = await app_up(app)
    await end_start(up.session)
    closed = await app_up(app)
    with pytest.raises(PortClosedError):
        await page_of(closed)
    return closed


async def test_a_closed_port_starts_the_held_version_once_for_every_request_that_met_it(world: AppWorld) -> None:
    app = await world.published("one")
    closed = await _closed(app)
    (world.workspace() / "site/page").write_text("kept")

    together = await asyncio.gather(app_up_again(app, closed), app_up_again(app, closed))
    late = await app_up_again(app, closed)

    assert [await page_of(up) for up in (*together, late)] == ["kept"] * 3
    assert world.starts() == 2


async def test_a_closed_port_ends_what_still_runs_of_the_start(world: AppWorld) -> None:
    app = await world.published("one")
    up = await app_up(app)
    earlier = _group(world)
    await app_up_again(app, up)
    assert not process_group_exists(earlier)
    assert world.starts() == 2


async def test_a_start_that_ends_without_listening_fails_before_the_timeout(
    world: AppWorld, caplog: pytest.LogCaptureFixture
) -> None:
    app = await world.published("one", start="echo no such table; exit 3")
    with pytest.raises(AppDidNotStartError, match="the live app of publication status did not start"):
        await app_up(app)

    row = world.row()
    assert (row.starting, row.held_version, row.start_outcome) == (False, app.number, "start_failed")
    assert row.start_error == f"the start command ended without listening on port {app.port}"
    assert row.start_output == "no such table\n"
    assert f"the live app of publication status, version {app.number} did not start" in caplog.text


async def test_a_start_that_does_not_answer_in_time_is_ended(world: AppWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    _start_timeout(monkeypatch, 1)
    app = await world.published("one", start="echo waiting; sleep 600")
    with pytest.raises(AppDidNotStartError):
        await app_up(app)

    row = world.row()
    assert (row.start_outcome, row.start_output) == ("start_failed", "waiting\n")
    assert row.start_error == f"port {app.port} did not answer within 1 seconds"
    assert not process_group_exists(_group(world))


async def _unprepared(*_args: Any, **_kwargs: Any) -> Any:
    raise SandboxError("the image cannot be pulled")


async def test_a_sandbox_that_cannot_be_prepared_is_the_row_s_error_and_the_next_request_tries_again(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = await world.published("one")
    with monkeypatch.context() as patched:
        patched.setattr(world.sandbox, "prepare_environment", _unprepared)
        with pytest.raises(AppUnavailableError, match="the live app of publication status has no sandbox up"):
            await app_up(app)

    row = world.row()
    failed = AppRow(started_at=row.started_at, start_outcome="sandbox_failed", start_error="the image cannot be pulled")
    assert row == failed
    assert row.started_at is not None
    assert f"the live app of publication status, version {app.number}" in caplog.text
    assert await page_of(await app_up(app)) == "one"


async def test_a_profile_the_owner_cannot_use_and_files_gone_from_storage_leave_no_app_up(world: AppWorld) -> None:
    app = await world.published("one", profile="off")
    with pytest.raises(AppUnavailableError):
        await app_up(app)
    assert world.row().start_error == "sandbox profile off is disabled"

    app = await world.published("two")
    world.storage.items.clear()
    with pytest.raises(AppUnavailableError):
        await app_up(app)
    assert (world.row().start_outcome, world.row().held_version) == ("sandbox_failed", None)
    assert world.starts() == 0


async def test_a_fill_that_fails_leaves_no_version_held_and_the_earlier_one_is_filled_again(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = await world.published("one")
    await app_up(earlier)
    later = await world.published("two")

    async def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise SandboxError("no space left on the disk")

    with monkeypatch.context() as patched:
        patched.setattr(HostRunSession, "_put_directory", disk_full)
        with pytest.raises(AppUnavailableError):
            await app_up(later)
    assert not (world.workspace() / "site").exists()
    assert (world.row().held_version, world.row().start_error) == (None, "no space left on the disk")

    assert await page_of(await app_up(earlier)) == "one"
    assert world.row().held_version == earlier.number


@pytest.mark.parametrize(
    ("outcome", "refused"), [("start_failed", AppDidNotStartError), ("sandbox_failed", AppUnavailableError)]
)
async def test_a_request_that_waited_on_another_worker_s_start_meets_its_failure(
    world: AppWorld, outcome: StartOutcome, refused: type[Exception]
) -> None:
    app = await world.published("one")
    hold = await _hold(world)
    asked = asyncio.create_task(app_up(app))
    assert not (await asyncio.wait([asked], timeout=STAYS_CLEAR_S))[0]
    await hold.release(LastStart(datetime.now(UTC), outcome, "the reason", None))
    with pytest.raises(refused):
        await asked
    assert await _sandboxes() == []


async def test_a_publication_deleted_while_its_app_was_waited_for_is_gone_and_no_sandbox_is_made(
    world: AppWorld,
) -> None:
    app = await world.published("one")
    await _hold(world)
    asked = asyncio.create_task(app_up(app))
    assert not (await asyncio.wait([asked], timeout=STAYS_CLEAR_S))[0]
    world.rows.delete_publication(world.record.document_id)
    with pytest.raises(RecordOutOfReachError):
        await asked
    assert await _sandboxes() == []


async def test_a_hold_let_go_with_no_start_leaves_the_app_to_the_request_that_waited(world: AppWorld) -> None:
    app = await world.published("one")
    hold = await _hold(world)
    asked = asyncio.create_task(app_up(app))
    assert not (await asyncio.wait([asked], timeout=STAYS_CLEAR_S))[0]
    await hold.let_go()
    assert await page_of(await asked) == "one"


async def test_a_hold_older_than_the_timeout_is_taken(world: AppWorld) -> None:
    app = await world.published("one")
    await _hold(world)
    world.rows.holds[world.record.document_id, "live"] -= timedelta(seconds=61)
    assert await page_of(await app_up(app)) == "one"


async def test_a_hold_is_renewed_for_as_long_as_the_sandbox_takes(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_timeout(monkeypatch, 1)
    app = await world.published("one")
    world.hold_creates()
    asked = asyncio.create_task(app_up(app))
    await wait_reached(world.creating, "the create")
    taken = world.rows.holds[world.record.document_id, "live"]
    await poll_until(lambda: world.rows.holds[world.record.document_id, "live"] > taken + timedelta(seconds=1))
    assert await world.rows.take_hold(world.record.document_id, "live") is None
    # The server of a loaded host may take longer than a second.
    _start_timeout(monkeypatch, 60)
    world.may_create.set()
    assert await page_of(await asked) == "one"


async def test_a_visitor_who_leaves_ends_no_start(world: AppWorld) -> None:
    app = await world.published("one")
    world.hold_creates()
    leaving = asyncio.create_task(app_up(app))
    await wait_reached(world.creating, "the create")
    waiting = asyncio.create_task(app_up(app))
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving
    world.may_create.set()
    assert await page_of(await waiting) == "one"
    assert world.starts() == 1


async def test_a_start_whose_hold_was_taken_over_writes_and_starts_nothing(
    world: AppWorld, caplog: pytest.LogCaptureFixture
) -> None:
    app = await world.published("one")
    world.hold_creates()
    asked = asyncio.create_task(app_up(app))
    await wait_reached(world.creating, "the create")
    world.rows.holds[world.record.document_id, "live"] -= timedelta(seconds=61)
    await _hold(world)
    world.may_create.set()
    with pytest.raises(LaneHoldLostError):
        await asked
    assert f"app-start-{world.record.document_id}-live ended with no outcome" in caplog.text
    assert world.row() == AppRow(starting=True)
    assert world.starts() == 0


async def test_a_version_with_no_content_is_refused_and_nothing_starts(world: AppWorld) -> None:
    settings = PublicationSettings()
    with pytest.raises(ValueError, match="version 1 of publication status has no app to run"):
        lane_version(world.record, settings, "test", number=1, body=world.record.live.body)
    published = PublicationVersionBody(
        kind="app", store="s", preview="abcd1234", environment=ENVIRONMENT, start="serve", port=8000
    )
    with pytest.raises(ValueError, match="names no folder"):
        lane_version(world.record, settings, "test", number=2, body=published)
    assert world.rows.rows == {}
    assert workspace_key(world.record.document_id, "test") not in world.sandbox.created_keys
