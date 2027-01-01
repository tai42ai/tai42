"""A published app visited at its addresses, and the state its owner reads of it: over a sandbox that runs here."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tai42_contract.publications import PublicationSettings
from tai42_contract.sandbox import SandboxError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.publications.app import PublicationAppView, get_publication_app
from tai42_skeleton.operations.publications.reads import list_publications
from tai42_skeleton.publications import app_door
from tai42_skeleton.publications.app_runtime import LaneVersion
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import every_role_reads_every_feature
from .._fakes.person_limits import MemoryPersonLimits, install_person_limits
from .._fakes.publications_pg import FakePublicationsPg
from ._app_world import AppWorld, app_world
from ._owner_names import name_the_owners
from ._published_world import PUBLISH_DOMAIN, publish_under, settings_reads, visitor

_ADDRESS = f"status.{PUBLISH_DOMAIN}"


@pytest.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, publications_pg: object, ledger_redis: object, open_reach: None, tmp_path: Path
) -> AsyncIterator[AppWorld]:
    monkeypatch.setattr(app_door, "_pools", {})
    async with app_world(monkeypatch, tmp_path) as made:
        publish_under(monkeypatch)
        name_the_owners(monkeypatch)
        every_role_reads_every_feature(monkeypatch)
        yield made
        for pool in app_door._pools.values():
            await pool.aclose()


@pytest.fixture
def limits(world: AppWorld, monkeypatch: pytest.MonkeyPatch) -> MemoryPersonLimits:
    """``alice`` may publish without going live."""
    limits = install_person_limits(monkeypatch, MemoryPersonLimits())
    limits.rows["alice"] = PersonLimitsOverride(publish_not_live=True)
    return limits


async def _visited(host: str = _ADDRESS) -> tuple[int, str]:
    async with visitor(host) as client:
        answer = await client.get("/page")
    return answer.status_code, answer.text


def _preview_of(version: LaneVersion) -> str:
    return f"status--{version.body.preview}.{PUBLISH_DOMAIN}"


async def _read() -> PublicationAppView:
    with bound_caller_identity("alice"):
        return await get_publication_app("status")


async def _listed() -> str | None:
    with bound_caller_identity("alice"):
        [listed] = (await list_publications()).items
    return listed.app_state


async def _save(world: AppWorld, settings: PublicationSettings) -> None:
    async with publication_settings_store().held(world.record.document_id) as held:
        await held.put(PublicationSettingsRow(settings, held.row.test_token))


async def test_an_app_is_asleep_until_its_first_visitor_and_up_after(world: AppWorld) -> None:
    await _save(world, PublicationSettings(sandbox_profile="small"))
    version = await world.published("one")
    before = await _read()
    assert (before.live.state, before.live.version, before.live.held_version) == ("asleep", version.number, None)

    assert await _visited() == (200, "one")

    after = (await _read()).live
    assert (after.state, after.held_version, after.held_profile) == ("up", version.number, "small")
    assert (after.started_at, after.start_error) == (world.row().started_at, None)
    assert after.started_at is not None
    assert await _listed() == "up"


async def test_an_app_is_visited_at_its_custom_domain(world: AppWorld) -> None:
    await _save(world, PublicationSettings(domain="www.example.org"))
    await world.published("one")
    assert await _visited("www.example.org") == (200, "one")


async def test_an_app_is_starting_while_a_visitor_waits_for_it(world: AppWorld) -> None:
    await world.published("one")
    world.hold_creates()
    async with asyncio.TaskGroup() as group:
        visit = group.create_task(_visited())
        await wait_reached(world.creating, "the create")
        assert ((await _read()).live.state, await _listed()) == ("starting", "starting")
        world.may_create.set()
    assert visit.result() == (200, "one")


async def test_the_start_output_is_the_log_while_the_app_is_up_and_what_the_start_left_once_it_sleeps(
    world: AppWorld,
) -> None:
    await world.published("one")
    await _visited()
    log = world.workspace() / ".tai42/start.log"
    log.write_text("written since the start\n")
    assert (await _read()).live.start_output == "written since the start\n"

    session = world.row().session
    assert session is not None
    await world.sandbox.sleep_session(session)

    asleep = (await _read()).live
    assert (asleep.state, asleep.start_output) == ("asleep", world.row().start_output)
    assert "written since the start" not in (asleep.start_output or "")
    assert await _listed() == "asleep"


async def test_a_new_version_is_held_from_the_next_visit_on(world: AppWorld) -> None:
    first = await world.published("one")
    await _visited()
    second = await world.published("two")
    behind = (await _read()).live
    assert (behind.state, behind.version, behind.held_version) == ("up", second.number, first.number)

    assert await _visited() == (200, "two")
    assert (await _read()).live.held_version == second.number


@pytest.mark.parametrize(
    ("start", "error"),
    [
        ("echo no such module; exit 1", "the start command ended without listening on port"),
        ("echo still loading; sleep 60", "did not answer within 1 seconds"),
    ],
)
async def test_an_app_that_does_not_start_is_its_page_and_failed_with_why(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch, start: str, error: str
) -> None:
    monkeypatch.setenv("TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", "1")
    reset_all_settings()
    version = await world.published("one", start=start)

    status, page = await _visited()

    assert (status, "The app did not start" in page) == (502, True)
    failed = (await _read()).live
    assert (failed.state, failed.held_version) == ("failed", version.number)
    assert error in (failed.start_error or "")
    assert start.split(";")[0].removeprefix("echo ") in (failed.start_output or "")
    assert await _listed() == "failed"


async def test_an_app_whose_sandbox_is_not_created_is_its_page_and_failed_with_why(
    world: AppWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.published("one")

    async def no_room(*_args: object, **_kwargs: object) -> None:
        raise SandboxError("no room for another sandbox")

    monkeypatch.setattr(world.sandbox, "_create_compute", no_room)
    status, page = await _visited()

    assert (status, "The app is unavailable" in page) == (503, True)
    failed = (await _read()).live
    assert (failed.state, failed.held_version, failed.start_output) == ("failed", None, None)
    assert "no room for another sandbox" in (failed.start_error or "")


@pytest.mark.usefixtures("limits")
async def test_a_version_under_test_runs_in_a_sandbox_of_its_own_at_its_preview_address(world: AppWorld) -> None:
    live = await world.published("live")
    under_test = await world.published("under test", lane="test")
    assert await _visited(_preview_of(under_test)) == (200, "under test")

    app = await _read()
    assert (app.live.state, app.live.version, app.live.held_version) == ("asleep", live.number, None)
    assert (app.test.state, app.test.version, app.test.held_version) == ("up", under_test.number, under_test.number)

    assert await _visited() == (200, "live")
    assert (world.starts("live"), world.starts("test")) == (1, 1)


@pytest.mark.usefixtures("limits")
async def test_a_visit_reads_the_settings_once_at_either_address(
    world: AppWorld, publications_pg: FakePublicationsPg
) -> None:
    await world.published("live")
    under_test = await world.published("under test", lane="test")
    for host in (_ADDRESS, _preview_of(under_test)):
        publications_pg.executed.clear()
        assert (await _visited(host))[0] == 200
        assert settings_reads(publications_pg) == 1


async def test_a_version_under_test_starts_nothing_once_its_owner_lost_the_grant(
    world: AppWorld, limits: MemoryPersonLimits
) -> None:
    await world.published("live")
    under_test = await world.published("under test", lane="test")
    limits.rows.clear()

    status, page = await _visited(_preview_of(under_test))

    assert (status, "Nothing here" in page) == (404, True)
    assert (await _read()).test.state == "nothing published"
    assert world.rows.rows == {}
