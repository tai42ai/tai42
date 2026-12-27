"""Store-level backup export/import for the tool-metadata Postgres tables.

Postgres is the durable source of truth, so these helpers operate at the SQL layer
directly — NOT through the typed store. The export is a faithful row copy of BOTH
``tool_folders`` (each ``id`` carried verbatim so the self-referential ``parent_id``
link survives) and ``tool_meta`` (the per-tool overlay rows). Import restores folders
before overlay rows (for the ``folder_id`` FK) and in topological order with their
real ``parent_id`` (see :func:`import_tool_meta`).

Registered ``secret=False`` (default-ON in the export UI): the overlay holds
organizational metadata only — no credentials.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from tai42_contract.backup import BackupSectionReport
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT


def _empty_report() -> BackupSectionReport:
    # ``skipped_existing`` (rows left untouched under ``skip``) is this section's own
    # count, so it rides ``details``.
    return BackupSectionReport(details={"skipped_existing": 0})


def _topological(folders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order ``folders`` so each is emitted only after its parent.

    Roots first, then folders whose parent is already placed or absent from the
    payload (a reference to a folder already restored). A payload the store can
    never emit — a parent cycle — makes no progress; those rows are appended in
    payload order so the FK surfaces the broken data loudly rather than looping.
    """
    by_id = {folder["id"]: folder for folder in folders}
    placed: set[str] = set()
    ordered: list[dict[str, Any]] = []
    remaining = list(folders)
    while remaining:
        ready = [
            folder
            for folder in remaining
            if folder["parent_id"] is None or folder["parent_id"] in placed or folder["parent_id"] not in by_id
        ]
        if not ready:
            ready = remaining
        for folder in ready:
            ordered.append(folder)
            placed.add(folder["id"])
        remaining = [folder for folder in remaining if folder["id"] not in placed]
    return ordered


async def export_tool_meta() -> dict[str, Any]:
    """Export every folder row and every overlay row verbatim, read as one snapshot.

    Each folder keeps its synthetic ``id`` and ``parent_id`` so the tree survives
    the round-trip; ``created_at`` is serialized so the original timestamps restore
    intact.
    """
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        await cur.execute("SELECT id, name, parent_id, created_at FROM tool_folders ORDER BY id")
        folders = [
            {
                "id": str(folder_id),
                "name": name,
                "parent_id": None if parent_id is None else str(parent_id),
                "created_at": created_at.isoformat(),
            }
            for folder_id, name, parent_id, created_at in await cur.fetchall()
        ]
        await cur.execute(
            "SELECT tool_name, display_name, folder_id, tags, hidden, badges, created_at "
            "FROM tool_meta ORDER BY tool_name"
        )
        rows = [
            {
                "tool_name": tool_name,
                "display_name": display_name,
                "folder_id": None if folder_id is None else str(folder_id),
                "tags": list(tags or []),
                "hidden": hidden,
                "badges": list(badges or []),
                "created_at": created_at.isoformat(),
            }
            for tool_name, display_name, folder_id, tags, hidden, badges, created_at in await cur.fetchall()
        ]
    return {"folders": folders, "rows": rows}


async def import_tool_meta(payload: dict[str, Any], mode: Literal["skip", "overwrite"] = "skip") -> BackupSectionReport:
    """Restore folder + overlay rows under their original keys.

    Folders are keyed by ``id``, overlay rows by ``tool_name``: under ``skip`` an
    already-present key is left untouched (``skipped_existing``); under ``overwrite``
    each row is an ``ON CONFLICT DO UPDATE``. In both modes an incoming folder with the
    parent and name of a present one IS that folder: what the payload holds under it
    lands there. A folder whose own id an incoming one was so taken as gets a new id
    under ``overwrite``, so the two stay apart.

    Folders are written before overlay rows (for the ``folder_id`` FK) and in
    TOPOLOGICAL order carrying their REAL ``parent_id`` — a blanket ``NULL`` first
    pass is WRONG because ``tool_folders`` is
    ``UNIQUE NULLS NOT DISTINCT (parent_id, name)``, so two folders sharing a ``name``
    under different parents would both collapse to ``(NULL, name)`` and collide.
    """
    report = _empty_report()
    folders = payload.get("folders") or []
    rows = payload.get("rows") or []

    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute("SELECT id, name, parent_id FROM tool_folders")
        existing_folders = {
            str(folder_id): (None if parent_id is None else str(parent_id), name)
            for folder_id, name, parent_id in await cur.fetchall()
        }
        await cur.execute("SELECT tool_name FROM tool_meta")
        existing_rows = {row[0] for row in await cur.fetchall()}

        # The folder each incoming id is restored as, and the present folders under
        # their place, kept as the restore moves them.
        restored_as: dict[str, str] = {}
        taken: set[str] = set()
        at_place = {place: folder_id for folder_id, place in existing_folders.items()}
        # Real parent_id in topological order (see _topological); a genuinely
        # dangling parent surfaces loudly as an FK violation.
        for folder in _topological(folders):
            parent_id = restored_as.get(folder["parent_id"], folder["parent_id"])
            place = (parent_id, folder["name"])
            folder_id = at_place[place] if place in at_place else folder["id"]
            if folder_id == folder["id"] and folder_id in taken and mode == "overwrite":
                folder_id = str(uuid4())
            restored_as[folder["id"]] = folder_id
            taken.add(folder_id)
            present = folder_id in existing_folders
            if present and mode == "skip":
                report.details["skipped_existing"] += 1
                continue
            if present:
                at_place.pop(existing_folders[folder_id], None)
            at_place[place] = folder_id
            existing_folders[folder_id] = place
            await cur.execute(
                "INSERT INTO tool_folders (id, name, parent_id, created_at) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET "
                "name = EXCLUDED.name, parent_id = EXCLUDED.parent_id, created_at = EXCLUDED.created_at",
                (
                    folder_id,
                    folder["name"],
                    parent_id,
                    datetime.fromisoformat(folder["created_at"]),
                ),
            )
            if present:
                report.updated += 1
            else:
                report.created += 1

        for row in rows:
            if row["tool_name"] in existing_rows and mode == "skip":
                report.details["skipped_existing"] += 1
                continue
            await cur.execute(
                "INSERT INTO tool_meta (tool_name, display_name, folder_id, tags, hidden, badges, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tool_name) DO UPDATE SET "
                "display_name = EXCLUDED.display_name, folder_id = EXCLUDED.folder_id, "
                "tags = EXCLUDED.tags, hidden = EXCLUDED.hidden, badges = EXCLUDED.badges, "
                "created_at = EXCLUDED.created_at",
                (
                    row["tool_name"],
                    row["display_name"],
                    restored_as.get(row["folder_id"], row["folder_id"]),
                    list(row["tags"] or []),
                    row["hidden"],
                    list(row["badges"] or []),
                    datetime.fromisoformat(row["created_at"]),
                ),
            )
            if row["tool_name"] in existing_rows:
                report.updated += 1
            else:
                report.created += 1

    return report
