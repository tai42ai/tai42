"""The uploaded jq library files' rows in the skeleton's Postgres store, the one the fleet shares.

A row holds a file's ownership and its text as its owner typed it. The copy the library builds from is a
stored object under the file's id, and no row holds it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, Final

from pydantic import Field
from tai42_contract.states.ownership import JqLibraryFileOwnership

from tai42_skeleton.db.owned_rows import ownership_column, read_owned_rows, require_owned_rows
from tai42_skeleton.db.transactions import skeleton_transaction

_STORE: Final = "jq library file store"


class JqLibraryFile(JqLibraryFileOwnership):
    """One uploaded jq library file: its ownership, its ``key`` and its text as typed."""

    key: str
    source: str = Field(repr=False)


def _file(row: Mapping[str, Any]) -> JqLibraryFile:
    return JqLibraryFile.model_validate({**row["ownership"], "key": row["key"], "source": row["source"]})


async def list_library_files() -> list[JqLibraryFile]:
    """Every uploaded file, in key order; a deployment with no skeleton database holds none."""
    rows = await read_owned_rows("SELECT key, ownership, source FROM jq_library_files ORDER BY key")
    return [_file(row) for row in rows]


def require_library_store() -> None:
    """Refuse, naming the setting, where no skeleton database is configured to hold the files' rows."""
    require_owned_rows(_STORE)


async def write_library_files(written: Collection[JqLibraryFile], deleted: Collection[str]) -> None:
    """Delete the rows of the keys ``deleted`` and store each of ``written``, new or in place, in one transaction."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor() as cur:
        if deleted:
            await cur.execute("DELETE FROM jq_library_files WHERE key = ANY(%s)", (list(deleted),))
        for file in written:
            await cur.execute(
                "INSERT INTO jq_library_files (key, ownership, source) VALUES (%s, %s, %s) "
                "ON CONFLICT (key) DO UPDATE SET ownership = EXCLUDED.ownership, source = EXCLUDED.source",
                (file.key, ownership_column(file), file.source),
            )


async def write_library_file_ownership(file: JqLibraryFile) -> bool:
    """Store ``file``'s ownership fields; returns whether the file stands."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE jq_library_files SET ownership = %s WHERE key = %s", (ownership_column(file), file.key)
        )
        return cur.rowcount > 0


__all__ = [
    "JqLibraryFile",
    "list_library_files",
    "require_library_store",
    "write_library_file_ownership",
    "write_library_files",
]
