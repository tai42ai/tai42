"""The concrete :class:`~tai42_contract.tool_meta.ToolMetaStore` — two plain Postgres tables behind the contract.

``tool_folders`` is a tree of real folder entities; ``tool_meta`` is a per-tool
overlay row keyed by tool name. Postgres is reached through the app-pooled
``PostgresClient`` (module-level ``client_ctx`` import so tests can monkeypatch the
seam), sharing one pool per DSN with the other durable stores. Each mutation runs
inside one ``conn.transaction()`` so a multi-statement change (the clean-slate
delete-then-re-key on :meth:`rename_tool`, the delete-dest before an upsert claim)
commits or rolls back as a unit.

Invariants the tables cannot express are enforced here:

* **cycle-freedom** — a folder may never become its own ancestor. A move walks the
  parent chain and raises :class:`FolderCycleError` on a loop; moves under a parent run
  one at a time, so each walks the tree the one before it left.
* **empty-folder delete** — a folder is deletable only when it holds no subfolders
  AND no overlay rows, else :class:`FolderNotEmptyError`.
* **clean-slate name reclaim** — the overlay row of a tool a plugin registers itself survives
  the plugin's uninstall and could collide with a name a DIFFERENT tool later claims; :meth:`rename_tool`
  deletes any pre-existing destination row before re-keying, so a freed name never
  inherits a ghost's overlay.

A folder id is a ``UUID``: any spelling of one names its folder, and text that is no UUID
names none. A folder a write names is locked to the end of its transaction, so it is never
deleted under a write that places something in it.

Idempotency exception to the raise-loudly rule: :meth:`delete_meta` and
:meth:`rename_tool` are NO-OPS when the tool owns no row — both run on EVERY preset
delete/rename and most tools never own a row. Every other failure (folder absent,
not empty, cycle, sibling-name conflict) raises loudly.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg.errors import UniqueViolation
from tai42_contract.tool_meta import (
    FolderCycleError,
    FolderNameConflictError,
    FolderNotEmptyError,
    FolderNotFoundError,
    FolderRecord,
    ToolMetaRecord,
    ToolMetaStore,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.lock_keys import TOOL_FOLDER_MOVE_LOCK_KEY
from tai42_skeleton.versioning.transaction import write_cursor

if TYPE_CHECKING:
    from tai42_contract.versioning import VersionedStoreTransaction


def _pool() -> AbstractAsyncContextManager[Any]:
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


def _folder_record(row: tuple[Any, ...]) -> FolderRecord:
    folder_id, name, parent_id = row
    return FolderRecord(id=str(folder_id), name=name, parent_id=None if parent_id is None else str(parent_id))


def _meta_record(row: tuple[Any, ...]) -> ToolMetaRecord:
    tool_name, display_name, folder_id, tags, hidden, badges = row
    return ToolMetaRecord(
        tool_name=tool_name,
        display_name=display_name,
        folder_id=None if folder_id is None else str(folder_id),
        tags=list(tags or []),
        hidden=hidden,
        badges=list(badges or []),
    )


class PostgresToolMetaStore(ToolMetaStore):
    """Postgres implementation of the tool-metadata overlay store."""

    # -- folders --------------------------------------------------------------

    async def create_folder(self, name: str, parent_id: str | None = None) -> FolderRecord:
        """Create a folder under ``parent_id`` (root when ``None``).

        A duplicate sibling name raises ``FolderNameConflictError``.
        """
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            parent = None if parent_id is None else (await self._require_folder(cur, parent_id)).id
            try:
                await cur.execute(
                    "INSERT INTO tool_folders (name, parent_id) VALUES (%s, %s) RETURNING id, name, parent_id",
                    (name, parent),
                )
            except UniqueViolation as exc:
                raise FolderNameConflictError(name, parent) from exc
            return _folder_record(_require_row(await cur.fetchone()))

    async def rename_folder(self, folder_id: str, name: str) -> FolderRecord:
        """Rename ``folder_id`` to ``name``; a duplicate sibling name raises ``FolderNameConflictError``."""
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            folder = await self._require_folder(cur, folder_id)
            try:
                await cur.execute(
                    "UPDATE tool_folders SET name = %s WHERE id = %s RETURNING id, name, parent_id",
                    (name, folder.id),
                )
            except UniqueViolation as exc:
                raise FolderNameConflictError(name, folder.parent_id) from exc
            return _folder_record(_require_row(await cur.fetchone()))

    async def move_folder(self, folder_id: str, parent_id: str | None) -> FolderRecord:
        """Move ``folder_id`` under ``parent_id`` (root when ``None``).

        A cycle raises ``FolderCycleError``; a destination name clash raises ``FolderNameConflictError``.
        """
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            # The move lock comes before any folder row's: taken after one, two moves could each
            # hold what the other waits for.
            if parent_id is not None:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (TOOL_FOLDER_MOVE_LOCK_KEY,))
            # Read the moving folder's name up front: on a destination-name clash the
            # UPDATE below aborts the transaction, so the conflict must be raised from
            # values already in hand — a SELECT after the failed UPDATE would itself
            # raise ``InFailedSqlTransaction`` and mask the real 409.
            folder = await self._require_folder(cur, folder_id)
            parent = None
            if parent_id is not None:
                parent = (await self._require_folder(cur, parent_id)).id
                await self._reject_cycle(cur, folder.id, parent)
            try:
                await cur.execute(
                    "UPDATE tool_folders SET parent_id = %s WHERE id = %s RETURNING id, name, parent_id",
                    (parent, folder.id),
                )
            except UniqueViolation as exc:
                # A destination sibling already holds this folder's name.
                raise FolderNameConflictError(folder.name, parent) from exc
            return _folder_record(_require_row(await cur.fetchone()))

    async def delete_folder(self, folder_id: str) -> None:
        """Delete an empty ``folder_id``; raises ``FolderNotEmptyError`` when it holds subfolders or overlay rows."""
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            folder = await self._require_folder(cur, folder_id)
            await cur.execute("SELECT 1 FROM tool_folders WHERE parent_id = %s LIMIT 1", (folder.id,))
            if await cur.fetchone() is not None:
                raise FolderNotEmptyError(folder_id)
            await cur.execute("SELECT 1 FROM tool_meta WHERE folder_id = %s LIMIT 1", (folder.id,))
            if await cur.fetchone() is not None:
                raise FolderNotEmptyError(folder_id)
            await cur.execute("DELETE FROM tool_folders WHERE id = %s", (folder.id,))

    async def list_folders(self) -> list[FolderRecord]:
        """Every folder, ordered by name."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT id, name, parent_id FROM tool_folders ORDER BY name")
            return [_folder_record(row) for row in await cur.fetchall()]

    # -- overlay --------------------------------------------------------------

    async def upsert_meta(
        self,
        tool_name: str,
        *,
        display_name: str | None,
        folder_id: str | None,
        tags: list[str],
        hidden: bool | None,
        badges: list[str] | None = None,
        tx: VersionedStoreTransaction | None = None,
    ) -> ToolMetaRecord:
        """Insert or replace the overlay row for ``tool_name``, within ``tx`` when given.

        ``created_at`` is preserved on conflict.
        """
        async with write_cursor(tx, _pool) as cur:
            if folder_id is not None:
                folder_id = (await self._require_folder(cur, folder_id)).id
            # ``created_at`` is stamped on first insert and preserved on conflict — an
            # upsert re-writes only the mutable overlay columns. A ``None`` ``badges``
            # writes the empty set.
            await cur.execute(
                "INSERT INTO tool_meta (tool_name, display_name, folder_id, tags, hidden, badges) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tool_name) DO UPDATE SET "
                "display_name = EXCLUDED.display_name, folder_id = EXCLUDED.folder_id, "
                "tags = EXCLUDED.tags, hidden = EXCLUDED.hidden, badges = EXCLUDED.badges "
                "RETURNING tool_name, display_name, folder_id, tags, hidden, badges",
                (tool_name, display_name, folder_id, list(tags), hidden, list(badges or [])),
            )
            return _meta_record(_require_row(await cur.fetchone()))

    async def merge_meta(self, tool_name: str, *, patch: dict[str, Any]) -> ToolMetaRecord:
        """Apply ``patch`` to ``tool_name``'s overlay row atomically, materializing the row when absent."""
        # Atomic read-modify-write: the whole merge-patch runs in ONE transaction so
        # two concurrent patches to the same tool serialize on a row lock instead of
        # racing on separate connections (a get-then-upsert split loses an update).
        #
        # ``INSERT ... ON CONFLICT DO UPDATE`` (a no-op self-write of ``tool_name``)
        # LOCKS the row — pre-existing OR freshly inserted — and RETURNS its current
        # columns in ONE statement, so the merge base is read under the lock with no
        # unlocked window. This must NOT be a ``DO NOTHING`` + follow-up
        # ``SELECT ... FOR UPDATE``: ``DO NOTHING`` does not lock a pre-existing
        # conflicting row, so a concurrent ``delete_meta`` (the preset-create
        # clean-slate cascade) could delete it in the gap before the locked read,
        # leaving that read with zero rows — the concurrent-boot ``RETURNING``-none
        # crash. With the lock taken by the upsert itself, a concurrent delete instead
        # blocks until we commit; and if a delete committed first, the row is simply
        # re-materialized here and the merge proceeds on a clean base.
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(
                "INSERT INTO tool_meta (tool_name) VALUES (%s) "
                "ON CONFLICT (tool_name) DO UPDATE SET tool_name = EXCLUDED.tool_name "
                "RETURNING display_name, folder_id, tags, hidden, badges",
                (tool_name,),
            )
            current = _require_row(await cur.fetchone())
            display_name = current[0]
            folder_id = None if current[1] is None else str(current[1])
            tags = list(current[2] or [])
            hidden = current[3]
            badges = list(current[4] or [])

            # Apply only the fields the caller sent; a present value writes (a present
            # ``None`` clears), ``tags``/``badges`` each replace the whole set.
            # ``display_name`` is already normalized upstream (blank-refusal is the
            # operation's job).
            if "display_name" in patch:
                display_name = patch["display_name"]
            if "folder_id" in patch:
                folder_id = patch["folder_id"]
            if "tags" in patch:
                tags = list(patch["tags"])
            if "hidden" in patch:
                hidden = patch["hidden"]
            if "badges" in patch:
                badges = list(patch["badges"])

            if folder_id is not None:
                folder_id = (await self._require_folder(cur, folder_id)).id
            await cur.execute(
                "UPDATE tool_meta SET display_name = %s, folder_id = %s, tags = %s, hidden = %s, badges = %s "
                "WHERE tool_name = %s "
                "RETURNING tool_name, display_name, folder_id, tags, hidden, badges",
                (display_name, folder_id, list(tags), hidden, list(badges), tool_name),
            )
            return _meta_record(_require_row(await cur.fetchone()))

    async def get_meta(self, tool_name: str) -> ToolMetaRecord | None:
        """The overlay row for ``tool_name``, or ``None`` when it owns none."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT tool_name, display_name, folder_id, tags, hidden, badges FROM tool_meta WHERE tool_name = %s",
                (tool_name,),
            )
            row = await cur.fetchone()
        return None if row is None else _meta_record(row)

    async def list_meta(self) -> list[ToolMetaRecord]:
        """Every overlay row, ordered by tool name."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT tool_name, display_name, folder_id, tags, hidden, badges FROM tool_meta ORDER BY tool_name"
            )
            return [_meta_record(row) for row in await cur.fetchall()]

    async def delete_meta(self, tool_name: str, *, tx: VersionedStoreTransaction | None = None) -> None:
        """Delete ``tool_name``'s overlay row, within ``tx`` when given; a no-op when it owns none."""
        # NO-OP when no row exists (most tools never own one, and this runs on every
        # preset delete) — a missing row is not an error here.
        async with write_cursor(tx, _pool) as cur:
            await cur.execute("DELETE FROM tool_meta WHERE tool_name = %s", (tool_name,))

    async def rename_tool(self, old_name: str, new_name: str, *, tx: VersionedStoreTransaction | None = None) -> None:
        """Re-key ``old_name``'s overlay row to ``new_name``, clearing any pre-existing destination row first.

        Runs within ``tx`` when given.
        """
        # Clean slate: delete any pre-existing destination row FIRST (a freed name must
        # never inherit a ghost's overlay), then re-key — both in one transaction so
        # the re-key can never hit a PK violation. When ``old_name`` owns no row the
        # re-key moves nothing, but the destination ghost is still cleared.
        async with write_cursor(tx, _pool) as cur:
            await cur.execute("DELETE FROM tool_meta WHERE tool_name = %s", (new_name,))
            await cur.execute("UPDATE tool_meta SET tool_name = %s WHERE tool_name = %s", (new_name, old_name))

    # -- internal helpers -----------------------------------------------------

    @staticmethod
    async def _require_folder(cur: Any, folder_id: str) -> FolderRecord:
        """The folder ``folder_id`` names, locked to the transaction's end, else raise :class:`FolderNotFoundError`.

        Its ``name`` lets a caller build a :class:`FolderNameConflictError` from values in hand, without a
        query in an already-aborted transaction.
        """
        try:
            key = UUID(folder_id)
        except ValueError as exc:
            raise FolderNotFoundError(folder_id) from exc
        await cur.execute("SELECT id, name, parent_id FROM tool_folders WHERE id = %s FOR UPDATE", (str(key),))
        row = await cur.fetchone()
        if row is None:
            raise FolderNotFoundError(folder_id)
        return _folder_record(row)

    @staticmethod
    async def _reject_cycle(cur: Any, folder_id: str, new_parent_id: str) -> None:
        """Refuse a move that would make ``folder_id`` its own ancestor.

        Walks the parent chain up from ``new_parent_id``: reaching ``folder_id`` is a cycle. ``UNION`` keeps
        each folder once, so the walk ends on a stored loop too.
        """
        await cur.execute(
            "WITH RECURSIVE ancestors AS ("
            "SELECT id, parent_id FROM tool_folders WHERE id = %s "
            "UNION "
            "SELECT f.id, f.parent_id FROM tool_folders f JOIN ancestors a ON f.id = a.parent_id"
            ") SELECT 1 FROM ancestors WHERE id = %s",
            (new_parent_id, folder_id),
        )
        if await cur.fetchone() is not None:
            raise FolderCycleError(folder_id)


def _require_row(row: tuple[Any, ...] | None) -> tuple[Any, ...]:
    """Return ``row`` or fail loudly.

    A ``RETURNING`` read the store issued must always produce a row; a ``None`` is a broken invariant, never normal.
    """
    if row is None:
        raise RuntimeError("expected a row from a RETURNING statement, got none")
    return row


def tool_meta_store() -> PostgresToolMetaStore:
    """Build the tool-metadata overlay store over its Postgres tables."""
    return PostgresToolMetaStore()
