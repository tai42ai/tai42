"""A published app's rows on a real Postgres: one per lane, written under the lane's hold, gone with the publication.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres; the baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import psycopg
import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.publications.app_rows import AppRow, AppRows, Lane, LaneHold, LaneHoldLostError, LastStart
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._store_sql import execute_store_sql

pytestmark = pytest.mark.integration

KIND = "publication"
STARTED_AT = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
STARTED_LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
async def publication(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, int]]:
    """A publication's name and document id."""
    require_real_pg("the published apps' table")
    # The suite's own fixture puts the versioned documents in memory.
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    monkeypatch.setenv("TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", "60")
    reset_all_settings()
    await apply_platform_chains()
    name = f"events-{uuid.uuid4().hex[:12]}"
    record = await PostgresVersionedStore().create(KIND, name, {"kind": "app"})
    yield name, record.id
    await execute_store_sql("DELETE FROM versioned_documents WHERE id = %s", (record.id,))


async def _held(document_id: int, lane: Lane = "live") -> LaneHold:
    hold = await AppRows().take_hold(document_id, lane)
    assert hold is not None
    return hold


async def _age_hold(document_id: int, seconds: int) -> None:
    await execute_store_sql(
        "UPDATE publication_apps SET starting_since = starting_since - make_interval(secs => %s) "
        "WHERE document_id = %s",
        (seconds, document_id),
    )


async def test_a_lane_has_no_row_before_its_first_hold(publication: tuple[str, int]) -> None:
    _, document_id = publication
    assert await AppRows().get(document_id, "live") is None
    await _held(document_id)
    assert await AppRows().get(document_id, "live") == AppRow(starting=True)
    assert await AppRows().get(document_id, "test") is None


async def test_each_lane_s_row_holds_what_was_written_of_it(publication: tuple[str, int]) -> None:
    _, document_id = publication
    live, test = await _held(document_id), await _held(document_id, "test")

    await live.write_sandbox("session-a", "small")
    await live.write_version(3)
    await live.release(LastStart(started_at=STARTED_AT, outcome="ok", error=None, output="listening\n"))
    await test.write_sandbox("session-b", None)
    await test.release(
        LastStart(
            started_at=STARTED_AT, outcome="start_failed", error="ended without listening", output="no such file\n"
        )
    )

    assert await AppRows().get(document_id, "live") == AppRow(
        session="session-a",
        held_version=3,
        held_profile="small",
        started_at=STARTED_AT,
        start_outcome="ok",
        start_output="listening\n",
    )
    assert await AppRows().get(document_id, "test") == AppRow(
        session="session-b",
        started_at=STARTED_AT,
        start_outcome="start_failed",
        start_error="ended without listening",
        start_output="no such file\n",
    )


async def test_a_fill_that_failed_leaves_the_lane_holding_no_version(publication: tuple[str, int]) -> None:
    _, document_id = publication
    hold = await _held(document_id)
    await hold.write_sandbox("session-a", "small")
    await hold.write_version(1)

    await hold.clear_version()
    await hold.release(
        LastStart(started_at=STARTED_AT, outcome="sandbox_failed", error="the disk is full", output=None)
    )

    assert await AppRows().get(document_id, "live") == AppRow(
        session="session-a",
        held_profile="small",
        started_at=STARTED_AT,
        start_outcome="sandbox_failed",
        start_error="the disk is full",
    )


async def test_a_sandbox_that_could_not_be_brought_up_is_told_from_a_start_that_failed(
    publication: tuple[str, int],
) -> None:
    _, document_id = publication
    hold = await _held(document_id)

    await hold.release(
        LastStart(started_at=STARTED_AT, outcome="sandbox_failed", error="the image is gone", output=None)
    )

    assert await AppRows().get(document_id, "live") == AppRow(
        started_at=STARTED_AT, start_outcome="sandbox_failed", start_error="the image is gone"
    )


async def test_the_table_refuses_an_outcome_no_start_has(publication: tuple[str, int]) -> None:
    _, document_id = publication
    await _held(document_id)
    with pytest.raises(psycopg.errors.CheckViolation):
        await execute_store_sql(
            "UPDATE publication_apps SET start_outcome = 'failed' WHERE document_id = %s", (document_id,)
        )


async def test_the_rows_are_gone_with_the_publication(publication: tuple[str, int]) -> None:
    name, document_id = publication
    hold = await _held(document_id)
    await _held(document_id, "test")

    await PostgresVersionedStore().delete(KIND, name)

    assert await AppRows().get(document_id, "live") is None
    assert await AppRows().get(document_id, "test") is None
    with pytest.raises(LaneHoldLostError):
        await hold.write_version(1)
    with pytest.raises(RecordOutOfReachError, match=f"publication {document_id} is not yours or does not exist"):
        await AppRows().take_hold(document_id, "live")


async def test_one_of_two_workers_wins_a_lane_and_the_released_lane_is_won_again(publication: tuple[str, int]) -> None:
    _, document_id = publication
    holds = await asyncio.gather(*(AppRows().take_hold(document_id, "live") for _ in range(2)))
    won = [hold for hold in holds if hold is not None]
    assert len(won) == 1

    await won[0].write_version(2)
    await won[0].release(LastStart(started_at=STARTED_AT, outcome="ok", error=None, output=""))
    await _held(document_id)

    row = await AppRows().get(document_id, "live")
    assert row is not None
    assert (row.held_version, row.start_outcome, row.starting) == (2, "ok", True)


async def test_a_hold_past_the_start_timeout_is_taken_and_its_writes_refused(publication: tuple[str, int]) -> None:
    _, document_id = publication
    lapsed = await _held(document_id)
    await _age_hold(document_id, 61)
    row = await AppRows().get(document_id, "live")
    assert row is not None
    assert not row.starting

    taken = await _held(document_id)

    with pytest.raises(LaneHoldLostError, match=f"publication {document_id}'s live app"):
        await lapsed.write_version(1)
    await taken.write_version(2)
    row = await AppRows().get(document_id, "live")
    assert row is not None
    assert row.held_version == 2


async def test_a_renewed_hold_stands_and_its_writes_land_beside_the_renewals(publication: tuple[str, int]) -> None:
    _, document_id = publication
    # A hold taken long before its worker's next act, on a moment the test knows.
    await execute_store_sql(
        "INSERT INTO publication_apps (document_id, lane, starting_since) VALUES (%s, 'live', %s)",
        (document_id, STARTED_LONG_AGO),
    )
    hold = LaneHold(document_id, "live", STARTED_LONG_AGO)

    await asyncio.gather(hold.renew(), hold.write_version(1), hold.renew(), hold.write_sandbox("session-a", None))

    assert await AppRows().take_hold(document_id, "live") is None
    assert await AppRows().get(document_id, "live") == AppRow(session="session-a", held_version=1, starting=True)


async def test_a_hold_let_go_leaves_the_last_start_and_the_lane_to_the_next(publication: tuple[str, int]) -> None:
    _, document_id = publication
    first = await _held(document_id)
    await first.release(LastStart(started_at=STARTED_AT, outcome="ok", error=None, output="listening\n"))
    before = await AppRows().get(document_id, "live")

    await (await _held(document_id)).let_go()

    assert await AppRows().get(document_id, "live") == before
    await _held(document_id)


@pytest.fixture
def short_timeout(publication: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    """A hold lapses after a second."""
    monkeypatch.setenv("TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", "1")
    reset_all_settings()


@pytest.mark.usefixtures("short_timeout")
async def test_a_kept_hold_stands_past_the_timeout_and_lapses_once_kept_no_more(publication: tuple[str, int]) -> None:
    _, document_id = publication
    hold = await _held(document_id)

    async with hold.kept():
        await asyncio.sleep(2)
        assert await AppRows().take_hold(document_id, "live") is None

    await asyncio.sleep(1.1)
    await _held(document_id)


@pytest.mark.usefixtures("short_timeout")
async def test_the_work_under_a_lost_hold_is_ended(publication: tuple[str, int]) -> None:
    _, document_id = publication
    hold = await _held(document_id)
    await _age_hold(document_id, 2)
    await _held(document_id)

    with pytest.raises(LaneHoldLostError):
        async with asyncio.timeout(WAIT_TIMEOUT_S), hold.kept():
            await asyncio.Event().wait()


async def test_the_work_s_own_error_leaves_a_kept_hold_as_itself(publication: tuple[str, int]) -> None:
    _, document_id = publication
    hold = await _held(document_id)
    with pytest.raises(OSError, match="the store is down"):
        async with hold.kept():
            raise OSError("the store is down")
    await hold.renew()
