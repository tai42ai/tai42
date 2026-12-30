"""The uploaded jq library files' table on a REAL Postgres.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.jq_library.store import (
    JqLibraryFile,
    list_library_files,
    write_library_file_ownership,
    write_library_files,
)

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration

# Their keys sort one way by bytes and the other way without case.
_CASE = JqLibraryFile(key="case.jq", source="def up: 1;\n", owner="user-a")
_SUMS = JqLibraryFile(key="Sums.jq", source="def sum: 2;", owner="user-b")


@pytest.fixture(autouse=True)
async def files() -> AsyncIterator[None]:
    require_real_pg("the real table")
    reset_all_settings()
    await apply_platform_chains()
    await write_library_files([_CASE, _SUMS], [])
    yield
    await execute_store_sql("DELETE FROM jq_library_files")


async def test_a_file_reads_back_as_written_in_byte_order_of_the_keys() -> None:
    assert await list_library_files() == [_SUMS, _CASE]


async def test_one_write_replaces_adds_and_deletes() -> None:
    replaced = _CASE.model_copy(update={"source": "def up: 3;"})
    added = JqLibraryFile(key="new.jq", source="def n: 0;", owner="user-a")

    await write_library_files([replaced, added], ["Sums.jq"])

    assert await list_library_files() == [replaced, added]


async def test_an_ownership_write_keeps_the_text_and_answers_whether_the_file_stands() -> None:
    shared = _CASE.reshared("*")

    assert await write_library_file_ownership(shared) is True
    assert await write_library_file_ownership(shared.model_copy(update={"key": "gone.jq"})) is False

    assert await list_library_files() == [_SUMS, shared]
