"""The one in-memory database: each statement on the part that serves it, one transaction over them all."""

from __future__ import annotations

from typing import Any

import pytest
from psycopg.errors import InFailedSqlTransaction

from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.tool_meta.store import PostgresToolMetaStore
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from ..runs.conftest import FakeRunIndexPg, serve_fake_run_index_pg
from ..tool_meta.conftest import FakeToolMetaPg, serve_fake_tool_meta_pg
from ..versioning.conftest import FakeVersioningPg, serve_fake_versioning_pg


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeVersioningPg, FakeToolMetaPg]:
    """The versioned documents and the tool overlay, in one database."""
    return serve_fake_versioning_pg(monkeypatch), serve_fake_tool_meta_pg(monkeypatch)


async def _write_both(**kwargs: Any) -> None:
    await PostgresVersionedStore().create("preset", "alerts", {"a": 1}, **kwargs)
    await PostgresToolMetaStore().rename_tool("status", "alerts", **kwargs)


async def _overlay_row() -> None:
    await PostgresToolMetaStore().upsert_meta("status", display_name="Status", folder_id=None, tags=[], hidden=None)


async def test_one_transaction_commits_in_every_part(tables: tuple[FakeVersioningPg, FakeToolMetaPg]) -> None:
    documents, overlay = tables
    await _overlay_row()
    async with PostgresVersionedStore().transaction() as tx:
        await _write_both(tx=tx)
    assert [document["name"] for document in documents.documents] == ["alerts"]
    assert set(overlay.meta) == {"alerts"}


async def test_a_block_that_raises_is_undone_in_every_part(tables: tuple[FakeVersioningPg, FakeToolMetaPg]) -> None:
    documents, overlay = tables
    await _overlay_row()

    async def failing() -> None:
        async with PostgresVersionedStore().transaction() as tx:
            await _write_both(tx=tx)
            raise LookupError("the caller's own")

    with pytest.raises(LookupError):
        await failing()
    assert documents.documents == []
    assert set(overlay.meta) == {"status"}


async def test_a_statement_that_raised_fails_every_later_one_of_its_transaction_whatever_its_part(
    tables: tuple[FakeVersioningPg, FakeToolMetaPg],
) -> None:
    documents, _ = tables
    documents.fault = ("SELECT id FROM versioned_documents", LookupError("the statement's"))
    async with skeleton_transaction() as conn:
        with pytest.raises(LookupError):
            await conn.execute("SELECT id FROM versioned_documents WHERE kind = %s AND name = %s", ("preset", "alerts"))
        with pytest.raises(InFailedSqlTransaction):
            await conn.execute("DELETE FROM tool_meta WHERE tool_name = %s", ("alerts",))
    async with skeleton_transaction() as conn:
        await conn.execute("DELETE FROM tool_meta WHERE tool_name = %s", ("alerts",))


@pytest.mark.usefixtures("tables")
async def test_a_statement_over_a_table_no_part_serves_is_refused_by_its_words() -> None:
    async with skeleton_reading(None) as conn:
        with pytest.raises(AssertionError, match="no part of the fake database serves: 'SELECT 1 FROM gadgets'"):
            await conn.execute("SELECT 1 FROM gadgets")


@pytest.mark.integration
@pytest.mark.usefixtures("tables")
async def test_under_a_live_postgres_a_statement_no_part_serves_runs_on_it() -> None:
    require_real_pg("a table no part of the fake database serves")
    async with skeleton_transaction() as conn:
        await conn.execute("DELETE FROM tool_meta WHERE tool_name = %s", ("alerts",))
        cur = await conn.execute("SELECT relname FROM pg_class WHERE relname = %s", ("pg_class",))
        assert await cur.fetchone() == ("pg_class",)


async def test_a_part_served_later_answers_for_its_tables_until_its_own_test_s_patch_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first: FakeRunIndexPg = serve_fake_run_index_pg(monkeypatch)
    statement = "SELECT run_id, entry FROM run_calls WHERE run_id = ANY(%s)"

    async def read() -> None:
        async with skeleton_reading(None) as conn:
            await conn.execute(statement, (["run-1"],))

    with pytest.MonkeyPatch.context() as inner:
        second = serve_fake_run_index_pg(inner)
        await read()
        assert (first.executed, second.executed) == ([], [statement])
    await read()
    assert (first.executed, second.executed) == ([statement], [statement])
