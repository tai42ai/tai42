"""A REAL Postgres round-trip of the tool-metadata backup section: seed a folder tree (two
folders sharing a name under DIFFERENT parents — legal only under the real
``UNIQUE NULLS NOT DISTINCT (parent_id, name)``) plus overlay rows spanning the tri-state
``hidden`` and the tag / badge arrays, export both tables, wipe, then import in the
section's topological order and assert the store reads the tree and overlays back — the
self-referential ``parent_id`` FK, the ``folder_id`` FK, and the ``hidden`` NULL/TRUE/FALSE
distinction all intact.

The SQL round-trip is pinned without a live store in ``test_backup.py``; only a real
database exercises the FKs and the composite unique. It needs a live backend: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from psycopg import AsyncCursor
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

import tai42_skeleton.db.transactions as transactions_module
import tai42_skeleton.tool_meta.store as tool_meta_store
from tai42_skeleton.tool_meta.backup import export_tool_meta, import_tool_meta
from tai42_skeleton.tool_meta.store import PostgresToolMetaStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresToolMetaStore, str]]:
    require_real_pg("the FKs + composite unique")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory fake;
    # seeding needs the REAL durable store, so restore the genuine pooled seam.
    monkeypatch.setattr(tool_meta_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_platform_chains()
    token = uuid.uuid4().hex[:12]
    await _wipe(token)
    yield PostgresToolMetaStore(), token
    await _wipe(token)


async def _wipe(token: str) -> None:
    # Overlay rows (folder_id FK) before folders; folders in one statement so a parent and its
    # child drop together without tripping the self-referential FK.
    await execute_store_sql("DELETE FROM tool_meta WHERE tool_name LIKE %s", (f"%{token}%",))
    await execute_store_sql("DELETE FROM tool_folders WHERE name LIKE %s", (f"%{token}%",))


def _scope(payload: dict[str, Any], folder_ids: set[str], token: str) -> dict[str, Any]:
    """Narrow the export to this run's folders + overlay rows — a shared database holds other
    tools' rows the round-trip must not touch."""
    return {
        "folders": [f for f in payload["folders"] if f["id"] in folder_ids],
        "rows": [r for r in payload["rows"] if token in r["tool_name"]],
    }


async def test_backup_round_trip_preserves_tree_and_tristate_hidden(
    real_store: tuple[PostgresToolMetaStore, str],
) -> None:
    store, token = real_store
    # Two roots, each with a child of the SAME name — legal only because the real unique is
    # ``NULLS NOT DISTINCT (parent_id, name)`` keyed on the DIFFERENT parents.
    root_a = await store.create_folder(f"root-a-{token}")
    root_b = await store.create_folder(f"root-b-{token}")
    child_a = await store.create_folder(f"child-{token}", parent_id=root_a.id)
    child_b = await store.create_folder(f"child-{token}", parent_id=root_b.id)
    folder_ids = {root_a.id, root_b.id, child_a.id, child_b.id}

    # Overlay rows spanning the tri-state ``hidden`` and the tag / badge arrays.
    await store.upsert_meta(
        f"{token}-filed", display_name="Filed", folder_id=child_a.id, tags=["x", "y"], hidden=True, badges=["beta"]
    )
    await store.upsert_meta(f"{token}-unopinion", display_name=None, folder_id=None, tags=[], hidden=None)
    await store.upsert_meta(f"{token}-forced-visible", display_name=None, folder_id=None, tags=[], hidden=False)

    payload = _scope(await export_tool_meta(), folder_ids, token)
    assert len(payload["folders"]) == 4
    assert len(payload["rows"]) == 3

    await _wipe(token)
    report = await import_tool_meta(payload)
    assert report.errors == []
    assert report.created == 7  # 4 folders + 3 overlay rows

    # The tree restored: the two same-named children survive under their real parents.
    by_id = {f.id: f for f in await store.list_folders()}
    assert (by_id[child_a.id].name, by_id[child_a.id].parent_id) == (f"child-{token}", root_a.id)
    assert (by_id[child_b.id].name, by_id[child_b.id].parent_id) == (f"child-{token}", root_b.id)

    # The tri-state ``hidden`` round-trips as three distinct values, and the placement / arrays
    # come back intact.
    filed = await store.get_meta(f"{token}-filed")
    assert filed is not None
    assert (filed.folder_id, filed.hidden, filed.tags, filed.badges) == (child_a.id, True, ["x", "y"], ["beta"])
    unopinion = await store.get_meta(f"{token}-unopinion")
    assert unopinion is not None
    assert unopinion.hidden is None
    forced_visible = await store.get_meta(f"{token}-forced-visible")
    assert forced_visible is not None
    assert forced_visible.hidden is False

    # A second import of the same payload is idempotent — every key already present.
    again = await import_tool_meta(payload)
    assert again.created == 0
    assert again.details["skipped_existing"] == 7


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_folder_of_a_present_ones_name_under_another_id_is_taken_as_that_folder(
    real_store: tuple[PostgresToolMetaStore, str], mode: Literal["skip", "overwrite"]
) -> None:
    store, token = real_store
    made = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    archive, child = str(uuid.uuid4()), str(uuid.uuid4())
    row = {"display_name": None, "tags": [], "hidden": None, "badges": [], "created_at": made}
    payload = {
        "folders": [
            {"id": child, "name": f"old-{token}", "parent_id": archive, "created_at": made},
            {"id": archive, "name": f"archive-{token}", "parent_id": None, "created_at": made},
        ],
        "rows": [
            {**row, "tool_name": f"{token}-filed", "folder_id": archive},
            {**row, "tool_name": f"{token}-deeper", "folder_id": child},
        ],
    }
    present = await store.create_folder(f"archive-{token}")

    report = await import_tool_meta(payload, mode)

    assert report.errors == []
    ours = {f.name: (f.id, f.parent_id) for f in await store.list_folders() if token in f.name}
    assert ours == {f"archive-{token}": (present.id, None), f"old-{token}": (child, present.id)}
    filed, deeper = await store.get_meta(f"{token}-filed"), await store.get_meta(f"{token}-deeper")
    assert filed is not None
    assert deeper is not None
    assert (filed.folder_id, deeper.folder_id) == (present.id, child)


async def test_an_export_reads_folders_and_rows_as_one_snapshot(
    real_store: tuple[PostgresToolMetaStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, token = real_store
    made: list[str] = []

    class _FilingBetweenTheReads(AsyncCursor[Any]):
        """Makes a folder and files a tool in it, as another user would, once the export read the folders."""

        async def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
            answered = await super().execute(query, *args, **kwargs)
            if not made and "FROM tool_folders" in str(query):
                folder = await store.create_folder(f"new-{token}")
                await store.upsert_meta(f"{token}-filed", display_name=None, folder_id=folder.id, tags=[], hidden=None)
                made.append(folder.id)
            return answered

    @asynccontextmanager
    async def exporting_ctx(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async with client_ctx(*args, **kwargs) as pool, pool.connection() as conn:
            monkeypatch.setattr(conn, "cursor_factory", _FilingBetweenTheReads)
            yield _OneConnection(conn)

    monkeypatch.setattr(transactions_module, "client_ctx", exporting_ctx)

    payload = await export_tool_meta()

    assert len(made) == 1
    assert made[0] not in {folder["id"] for folder in payload["folders"]}
    assert f"{token}-filed" not in {row["tool_name"] for row in payload["rows"]}


class _OneConnection:
    """A pool of the one connection it is given."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        yield self._conn
