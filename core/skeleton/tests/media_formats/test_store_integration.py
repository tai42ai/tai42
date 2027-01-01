"""The conversions' store on a REAL Postgres: its lists, the one default of a pair in each, and its restore.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.errors import CheckViolation, UniqueViolation
from tai42_contract.media_formats import MediaConversionDeclare, MediaConversionRecord
from tai42_kit.time_testing import poll_until
from tests._store_sql import execute_store_sql, lock_waiters

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.media_formats.store import (
    conversions_naming,
    declare_conversion,
    every_conversion,
    list_conversions,
    read_defaults,
    remove_conversion,
    remove_conversions_of,
    restore_conversions,
    set_default_conversion,
)

from ._own_from_format import pdf

__all__ = ["pdf"]

pytestmark = pytest.mark.integration

_TEXT = "text/plain"
_ALICE, _BOB = "alice", "bob"
_LISTS = (None, _ALICE, _BOB)
_LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


async def _declare(
    owner: str | None, from_format: str, tool: str, *, make_default: bool = False
) -> MediaConversionRecord | None:
    declared = MediaConversionDeclare(from_format=from_format, to_format=_TEXT, tool=tool, make_default=make_default)
    return await declare_conversion(owner, declared, file_argument="source", declared_by=owner or "root")


async def _tools(owner: str | None, from_format: str) -> dict[str, bool]:
    """Each tool of the pair in ``owner``'s own list with whether it is the default, in the order declared."""
    return {
        row.tool: row.is_default
        for row in await every_conversion()
        if row.owner == owner and row.from_format == from_format
    }


def _record(
    owner: str | None, from_format: str, tool: str, *, is_default: bool, declared_at: datetime = _LONG_AGO
) -> MediaConversionRecord:
    return MediaConversionRecord(
        owner=owner,
        from_format=from_format,
        to_format=_TEXT,
        tool=tool,
        file_argument="document",
        is_default=is_default,
        declared_by="carol",
        declared_at=declared_at,
    )


@pytest.mark.parametrize("owner", _LISTS)
async def test_the_first_tool_of_a_pair_is_its_default_and_a_later_one_only_where_asked(
    pdf: str, owner: str | None
) -> None:
    first = await _declare(owner, pdf, "first")
    assert first is not None
    assert (first.owner, first.tool, first.file_argument, first.is_default) == (owner, "first", "source", True)
    assert first.declared_by == (owner or "root")

    second = await _declare(owner, pdf, "second")
    assert second is not None
    assert second.is_default is False
    assert await _tools(owner, pdf) == {"first": True, "second": False}

    third = await _declare(owner, pdf, "third", make_default=True)
    assert third is not None
    assert third.is_default is True
    assert await _tools(owner, pdf) == {"first": False, "second": False, "third": True}


@pytest.mark.parametrize("owner", _LISTS)
async def test_a_tool_the_list_has_for_the_pair_is_not_declared_again(pdf: str, owner: str | None) -> None:
    await _declare(owner, pdf, "first")
    await _declare(owner, pdf, "second")
    assert await _declare(owner, pdf, "second", make_default=True) is None
    assert await _tools(owner, pdf) == {"first": True, "second": False}


async def test_the_lists_hold_the_same_pair_and_tool_side_by_side(pdf: str) -> None:
    for owner in _LISTS:
        await _declare(owner, pdf, "reader")
    await _declare(_ALICE, pdf, "scan", make_default=True)

    assert await _tools(None, pdf) == {"reader": True}
    assert await _tools(_ALICE, pdf) == {"reader": False, "scan": True}
    assert await _tools(_BOB, pdf) == {"reader": True}


async def test_a_list_is_read_with_the_one_for_everyone_and_never_another_s(pdf: str) -> None:
    for owner in (_BOB, _ALICE, None):
        await _declare(owner, pdf, "reader")

    def owners(rows: list[MediaConversionRecord]) -> list[str | None]:
        return [row.owner for row in rows if row.from_format == pdf]

    assert owners(await list_conversions(_ALICE)) == [None, _ALICE]
    assert owners(await list_conversions(None)) == [None]
    assert owners(await every_conversion()) == [None, _ALICE, _BOB]


async def test_the_conversions_that_name_a_tool_are_found_in_every_list(pdf: str) -> None:
    await _declare(None, pdf, f"{pdf}-a")
    await _declare(_ALICE, pdf, f"{pdf}-b")
    await _declare(_BOB, pdf, f"{pdf}-c")
    held = await conversions_naming([f"{pdf}-a", f"{pdf}-b"])
    assert [(row.owner, row.tool) for row in held] == [(None, f"{pdf}-a"), (_ALICE, f"{pdf}-b")]
    assert await conversions_naming([]) == []


async def test_one_read_answers_the_default_that_counts_for_each_owner(pdf: str) -> None:
    await _declare(None, pdf, "reader")
    await _declare(_ALICE, pdf, "first")
    await _declare(_ALICE, pdf, "gone", make_default=True)
    await _declare("dave", pdf, "other")

    defaults = await read_defaults([_ALICE, _BOB])

    counting = {owner: defaults.counting_for(owner, pdf, _TEXT) for owner in (_ALICE, _BOB)}
    assert {owner: row and row.tool for owner, row in counting.items()} == {_ALICE: "gone", _BOB: "reader"}
    assert defaults.counting_for(_ALICE, f"{pdf}-none", _TEXT) is None


@pytest.mark.parametrize("owner", _LISTS)
async def test_the_default_moves_within_its_list_alone(pdf: str, owner: str | None) -> None:
    for each in _LISTS:
        await _declare(each, pdf, "first")
        await _declare(each, pdf, "second")

    moved = await set_default_conversion(owner, pdf, _TEXT, "second")

    assert moved is not None
    assert (moved.owner, moved.tool, moved.is_default) == (owner, "second", True)
    for each in _LISTS:
        assert await _tools(each, pdf) == {"first": each != owner, "second": each == owner}


async def test_a_default_the_list_does_not_have_changes_nothing(pdf: str) -> None:
    await _declare(None, pdf, "reader")
    await _declare(_ALICE, pdf, "scan")
    assert await set_default_conversion(_ALICE, pdf, _TEXT, "reader") is None
    assert await _tools(_ALICE, pdf) == {"scan": True}
    assert await _tools(None, pdf) == {"reader": True}


@pytest.mark.parametrize("owner", _LISTS)
async def test_a_removed_default_goes_to_the_one_declared_first_among_the_others(pdf: str, owner: str | None) -> None:
    # The names stand against the order declared, so the order is what decides.
    for tool in ("c", "b", "a"):
        await _declare(owner, pdf, tool)
    assert await remove_conversion(owner, pdf, _TEXT, "c") is True
    assert await _tools(owner, pdf) == {"b": True, "a": False}


async def test_a_removed_tool_that_is_no_default_leaves_the_default(pdf: str) -> None:
    await _declare(None, pdf, "first")
    await _declare(None, pdf, "second", make_default=True)
    assert await remove_conversion(None, pdf, _TEXT, "first") is True
    assert await _tools(None, pdf) == {"second": True}


async def test_the_last_conversion_removed_leaves_the_pair_with_none(pdf: str) -> None:
    await _declare(None, pdf, "reader")
    await _declare(_ALICE, pdf, "scan")
    assert await remove_conversion(_ALICE, pdf, _TEXT, "scan") is True
    assert await _tools(_ALICE, pdf) == {}
    assert await _tools(None, pdf) == {"reader": True}
    assert await remove_conversion(_ALICE, pdf, _TEXT, "scan") is False
    assert await remove_conversion(_ALICE, pdf, _TEXT, "reader") is False


@pytest.mark.parametrize("owner", _LISTS)
async def test_two_writers_at_once_leave_one_default(pdf: str, owner: str | None) -> None:
    async with skeleton_transaction() as conn:
        await conn.execute("LOCK TABLE media_conversions IN SHARE ROW EXCLUSIVE MODE")
        writers = [
            asyncio.create_task(_declare(owner, pdf, tool, make_default=make_default))
            for tool, make_default in (("a", False), ("b", False), ("c", True), ("d", True))
        ]

        async def all_wait() -> bool:
            return await lock_waiters() >= len(writers)

        await poll_until(all_wait)
    declared = await asyncio.gather(*writers)

    assert all(row is not None for row in declared)
    tools = await _tools(owner, pdf)
    assert sorted(tools) == ["a", "b", "c", "d"]
    assert list(tools.values()).count(True) == 1


async def test_the_table_refuses_a_second_default_a_second_row_and_two_equal_formats(pdf: str) -> None:
    insert = (
        "INSERT INTO media_conversions (owner, from_format, to_format, tool, file_argument, is_default, declared_by) "
        "VALUES (%s, %s, %s, %s, 'source', %s, 'root')"
    )
    for owner in _LISTS:
        await execute_store_sql(insert, (owner, pdf, _TEXT, "first", True))
        with pytest.raises(UniqueViolation, match="media_conversions_default"):
            await execute_store_sql(insert, (owner, pdf, _TEXT, "second", True))
        with pytest.raises(UniqueViolation, match="media_conversions_tool_unique"):
            await execute_store_sql(insert, (owner, pdf, _TEXT, "first", False))
    with pytest.raises(CheckViolation):
        await execute_store_sql(insert, (None, pdf, pdf, "first", False))


async def test_an_owner_s_list_goes_in_the_caller_s_transaction(pdf: str) -> None:
    for owner in _LISTS:
        await _declare(owner, pdf, "reader")

    async def refused_removal() -> None:
        async with skeleton_transaction() as conn:
            await remove_conversions_of(_ALICE, conn)
            raise RuntimeError("refused")

    with pytest.raises(RuntimeError, match="refused"):
        await refused_removal()
    assert await _tools(_ALICE, pdf) == {"reader": True}

    async with skeleton_transaction() as conn:
        await remove_conversions_of(_ALICE, conn)
    assert await _tools(_ALICE, pdf) == {}
    assert await _tools(None, pdf) == {"reader": True}
    assert await _tools(_BOB, pdf) == {"reader": True}


async def test_a_restore_without_overwrite_leaves_what_stands_and_adds_the_rest(pdf: str) -> None:
    empty_pair = f"{pdf}-empty"
    stood = await _declare(None, pdf, "reader")
    outcomes = await restore_conversions(
        [
            _record(None, pdf, "reader", is_default=False),
            _record(None, pdf, "scan", is_default=True),
            _record(_ALICE, empty_pair, "first", is_default=False),
            _record(_ALICE, empty_pair, "second", is_default=True, declared_at=_LONG_AGO + timedelta(days=1)),
        ],
        overwrite=False,
    )
    assert outcomes == ["skipped_existing", "created", "created", "created"]
    assert await _tools(None, pdf) == {"scan": False, "reader": True}
    assert stood in await every_conversion()
    # A pair with no default in its list takes the backup's.
    assert await _tools(_ALICE, empty_pair) == {"first": False, "second": True}


async def test_a_restore_with_overwrite_writes_what_stands_and_removes_nothing(pdf: str) -> None:
    for tool in ("reader", "kept"):
        await _declare(_ALICE, pdf, tool)
    backup = [_record(_ALICE, pdf, "reader", is_default=False), _record(_ALICE, pdf, "scan", is_default=True)]
    assert await restore_conversions(backup, overwrite=True) == ["updated", "created"]
    assert [row for row in await every_conversion() if row.from_format == pdf and row.tool != "kept"] == backup
    assert await _tools(_ALICE, pdf) == {"reader": False, "scan": True, "kept": False}


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_restore_that_names_no_default_of_a_pair_leaves_it_with_one(pdf: str, overwrite: bool) -> None:
    later = _LONG_AGO + timedelta(days=1)
    await restore_conversions(
        [
            _record(_ALICE, pdf, "a", is_default=False, declared_at=later),
            _record(_ALICE, pdf, "b", is_default=False),
        ],
        overwrite=overwrite,
    )
    assert await _tools(_ALICE, pdf) == {"b": True, "a": False}
