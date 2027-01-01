"""The in-memory rows of the published apps hold a lane as the table does."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.publications.app_rows import AppRow, LaneHold, LaneHoldLostError, LastStart
from tai42_skeleton.publications.settings import publications_settings

from .publication_app_rows import MemoryAppRows

PUBLICATION = 7
STARTED_AT = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
FAILED = LastStart(started_at=STARTED_AT, outcome="sandbox_failed", error="the image is gone", output=None)


async def _held(rows: MemoryAppRows) -> LaneHold:
    hold = await rows.take_hold(PUBLICATION, "live")
    assert hold is not None
    return hold


def _lapse(rows: MemoryAppRows) -> None:
    rows.holds[PUBLICATION, "live"] -= timedelta(seconds=publications_settings().start_timeout_seconds + 1)


async def test_a_held_lane_is_written_by_its_holder_and_taken_again_once_released() -> None:
    rows = MemoryAppRows()
    hold = await _held(rows)
    assert await rows.get(PUBLICATION, "live") == AppRow(starting=True)
    assert await rows.take_hold(PUBLICATION, "live") is None

    await hold.write_sandbox("session-a", "small")
    await hold.renew()
    await hold.write_version(3)
    await hold.release(FAILED)

    assert await rows.get(PUBLICATION, "live") == AppRow(
        session="session-a",
        held_version=3,
        held_profile="small",
        started_at=STARTED_AT,
        start_outcome="sandbox_failed",
        start_error="the image is gone",
    )
    with pytest.raises(LaneHoldLostError):
        await hold.write_version(4)
    await _held(rows)


async def test_a_cleared_version_is_held_no_more() -> None:
    rows = MemoryAppRows()
    hold = await _held(rows)
    await hold.write_sandbox("session-a", "small")
    await hold.write_version(3)

    await hold.clear_version()

    assert await rows.get(PUBLICATION, "live") == AppRow(session="session-a", held_profile="small", starting=True)


async def test_a_lapsed_hold_is_taken_and_every_write_under_it_refused() -> None:
    rows = MemoryAppRows()
    lapsed = await _held(rows)
    _lapse(rows)
    assert await rows.get(PUBLICATION, "live") == AppRow()
    taken = await _held(rows)

    for write in (
        lapsed.renew(),
        lapsed.write_sandbox("session-a", None),
        lapsed.clear_version(),
        lapsed.write_version(1),
        lapsed.release(FAILED),
        lapsed.let_go(),
    ):
        with pytest.raises(LaneHoldLostError):
            await write
    await taken.write_version(2)
    assert await rows.get(PUBLICATION, "live") == AppRow(held_version=2, starting=True)


async def test_a_hold_let_go_leaves_the_last_start_and_the_lane_to_the_next() -> None:
    rows = MemoryAppRows()
    await (await _held(rows)).release(FAILED)
    before = await rows.get(PUBLICATION, "live")

    await (await _held(rows)).let_go()

    assert await rows.get(PUBLICATION, "live") == before
    await _held(rows)


async def test_a_deleted_publication_has_no_rows_and_takes_no_hold() -> None:
    rows = MemoryAppRows()
    hold = await _held(rows)

    rows.delete_publication(PUBLICATION)

    assert await rows.get(PUBLICATION, "live") is None
    with pytest.raises(LaneHoldLostError):
        await hold.renew()
    with pytest.raises(RecordOutOfReachError):
        await rows.take_hold(PUBLICATION, "live")


async def test_a_lane_a_test_sets_starting_is_held() -> None:
    rows = MemoryAppRows()
    rows.rows[PUBLICATION, "live"] = AppRow(starting=True)
    assert await rows.take_hold(PUBLICATION, "live") is None
