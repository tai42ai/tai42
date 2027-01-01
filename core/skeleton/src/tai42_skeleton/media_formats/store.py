"""The declared conversions, rows of ``media_conversions``: the list for everyone and each principal's own.

A list is named by its owner, ``None`` for everyone's. A pair with a conversion in a list has exactly one
default there. The writers of the table run one after the other, so two writes of one pair never each
leave a default.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, Literal, LiteralString

from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import dict_row
from tai42_contract.media_formats import MediaConversionDeclare, MediaConversionRecord
from tai42_kit.clients.impl.postgres import read_connection
from tai42_kit.db import component_store_configured

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.owned_rows import owned_rows_pool, require_owned_rows
from tai42_skeleton.db.transactions import skeleton_transaction

_STORE: Final = "media conversions store"

_COLUMNS: Final = "owner, from_format, to_format, tool, file_argument, is_default, declared_by, declared_at"

_SELECT: Final = f"SELECT {_COLUMNS} FROM media_conversions"  # noqa: S608 -- constant fragment

_IN_ORDER: Final = "ORDER BY owner NULLS FIRST, from_format, to_format, declared_at, tool"

_OF_PAIR: Final = "owner IS NOT DISTINCT FROM %(owner)s AND from_format = %(from_format)s AND to_format = %(to_format)s"

_CLEAR_DEFAULT: Final = f"UPDATE media_conversions SET is_default = false WHERE {_OF_PAIR} AND is_default"  # noqa: S608 -- constant fragment

_SET_DEFAULT: Final = f"UPDATE media_conversions SET is_default = true WHERE {_OF_PAIR} AND tool = %(tool)s"  # noqa: S608 -- constant fragment

_NONE_IS_DEFAULT: Final = f"NOT EXISTS (SELECT 1 FROM media_conversions WHERE {_OF_PAIR} AND is_default)"  # noqa: S608 -- constant fragment

# The pair's first declared becomes its default where it has none.
_FILL_DEFAULT: Final = (
    f"UPDATE media_conversions SET is_default = true WHERE {_OF_PAIR} AND {_NONE_IS_DEFAULT} "  # noqa: S608 -- constant fragment
    f"AND tool = (SELECT tool FROM media_conversions WHERE {_OF_PAIR} ORDER BY declared_at, tool LIMIT 1)"
)

type RestoreConversionOutcome = Literal["created", "updated", "skipped_existing"]


@dataclass(frozen=True, slots=True)
class DefaultConversions:
    """The defaults of the list for everyone and of the owners' own lists, as one read gave them."""

    by_list: Mapping[tuple[str | None, str, str], MediaConversionRecord]

    def counting_for(self, owner: str, from_format: str, to_format: str) -> MediaConversionRecord | None:
        """The default that counts on a place of ``owner``: their own of the pair, else the one for everyone.

        Whether its tool is loaded is not asked. ``None`` where neither list has the pair.
        """
        own = self.by_list.get((owner, from_format, to_format))
        return own if own is not None else self.by_list.get((None, from_format, to_format))


def _pair(owner: str | None, from_format: str, to_format: str) -> dict[str, Any]:
    return {"owner": owner, "from_format": from_format, "to_format": to_format}


async def _read(statement: LiteralString, params: Mapping[str, Any]) -> list[MediaConversionRecord]:
    """The rows ``statement`` selects; a deployment with no skeleton database holds none."""
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    async with owned_rows_pool(_STORE) as pool, read_connection(pool) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(statement, params)
        return [MediaConversionRecord.model_validate(row) for row in await cur.fetchall()]


@asynccontextmanager
async def _writing() -> AsyncIterator[AsyncCursor[dict[str, Any]]]:
    """A cursor inside one transaction that holds off every other writer of the table; reads go on."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("LOCK TABLE media_conversions IN SHARE ROW EXCLUSIVE MODE")
        yield cur


async def _make_default(cur: AsyncCursor[dict[str, Any]], row: Mapping[str, Any]) -> None:
    await cur.execute(_CLEAR_DEFAULT, row)
    await cur.execute(_SET_DEFAULT, row)


async def _standing(cur: AsyncCursor[dict[str, Any]], row: Mapping[str, Any]) -> MediaConversionRecord | None:
    """The conversion that stands in ``row``'s list for its pair and tool."""
    await cur.execute(f"{_SELECT} WHERE {_OF_PAIR} AND tool = %(tool)s", row)
    stored = await cur.fetchone()
    return None if stored is None else MediaConversionRecord.model_validate(stored)


async def list_conversions(owner: str | None) -> list[MediaConversionRecord]:
    """Every conversion for everyone, then ``owner``'s own; each list by pair, a pair's in the order declared."""
    return await _read(f"{_SELECT} WHERE owner IS NULL OR owner = %(owner)s {_IN_ORDER}", {"owner": owner})


async def every_conversion() -> list[MediaConversionRecord]:
    """Every conversion of every list, those for everyone first, in :func:`list_conversions`' order."""
    return await _read(f"{_SELECT} {_IN_ORDER}", {})


async def conversions_naming(tools: Collection[str]) -> list[MediaConversionRecord]:
    """Every conversion of every list whose tool is one of ``tools``, in :func:`list_conversions`' order."""
    return await _read(f"{_SELECT} WHERE tool = ANY(%(tools)s) {_IN_ORDER}", {"tools": list(tools)})


async def read_defaults(owners: Collection[str]) -> DefaultConversions:
    """The defaults of the list for everyone and of the own lists of ``owners``, in one read."""
    rows = await _read(
        f"{_SELECT} WHERE is_default AND (owner IS NULL OR owner = ANY(%(owners)s))", {"owners": list(owners)}
    )
    return DefaultConversions({(row.owner, row.from_format, row.to_format): row for row in rows})


async def declare_conversion(
    owner: str | None, declared: MediaConversionDeclare, *, file_argument: str, declared_by: str
) -> MediaConversionRecord | None:
    """Add ``declared`` to ``owner``'s list; ``None``, nothing written, where the list has the pair with this tool.

    It is the pair's default where ``make_default`` asks so or the list has no other of the pair.
    ``file_argument`` is the argument that takes the file, whether ``declared`` names it or not.
    """
    row = {
        **_pair(owner, declared.from_format, declared.to_format),
        "tool": declared.tool,
        "file_argument": file_argument,
        "declared_by": declared_by,
    }
    async with _writing() as cur:
        await cur.execute(
            "INSERT INTO media_conversions (owner, from_format, to_format, tool, file_argument, is_default, "
            "declared_by) VALUES (%(owner)s, %(from_format)s, %(to_format)s, %(tool)s, %(file_argument)s, false, "
            "%(declared_by)s) ON CONFLICT DO NOTHING",
            row,
        )
        if cur.rowcount == 0:
            return None
        if declared.make_default:
            await _make_default(cur, row)
        else:
            await cur.execute(_FILL_DEFAULT, row)
        return await _standing(cur, row)


async def set_default_conversion(
    owner: str | None, from_format: str, to_format: str, tool: str
) -> MediaConversionRecord | None:
    """Make ``tool`` the pair's default in ``owner``'s list; ``None``, nothing changed, where the list has it not."""
    row = {**_pair(owner, from_format, to_format), "tool": tool}
    async with _writing() as cur:
        if await _standing(cur, row) is None:
            return None
        await _make_default(cur, row)
        return await _standing(cur, row)


async def remove_conversion(owner: str | None, from_format: str, to_format: str, tool: str) -> bool:
    """Remove one conversion of ``owner``'s list; returns whether it stood.

    Where it was the default, the one declared first among the pair's others there becomes it in the
    same transaction.
    """
    row = {**_pair(owner, from_format, to_format), "tool": tool}
    async with _writing() as cur:
        await cur.execute(f"DELETE FROM media_conversions WHERE {_OF_PAIR} AND tool = %(tool)s", row)  # noqa: S608 -- constant fragment
        if cur.rowcount == 0:
            return False
        await cur.execute(_FILL_DEFAULT, row)
        return True


async def remove_conversions_of(owner: str, conn: AsyncConnection[Any]) -> None:
    """Delete ``owner``'s own list in the caller's transaction on ``conn``."""
    await conn.execute("DELETE FROM media_conversions WHERE owner = %s", (owner,))


async def restore_conversions(
    conversions: Sequence[MediaConversionRecord], *, overwrite: bool
) -> list[RestoreConversionOutcome]:
    """Write each conversion as given, in one transaction; returns each one's outcome. None is removed.

    One that stands in its list for its pair and tool is replaced with ``overwrite`` and left as it is
    without. A default among them becomes its pair's with ``overwrite``, and without only where the pair
    has none in that list.
    """
    outcomes: list[RestoreConversionOutcome] = []
    async with _writing() as cur:
        for conversion in conversions:
            row = conversion.model_dump()
            await cur.execute(
                f"INSERT INTO media_conversions ({_COLUMNS}) VALUES (%(owner)s, %(from_format)s, %(to_format)s, "  # noqa: S608 -- constant fragment
                "%(tool)s, %(file_argument)s, false, %(declared_by)s, %(declared_at)s) ON CONFLICT DO NOTHING",
                row,
            )
            if cur.rowcount > 0:
                outcomes.append("created")
            elif not overwrite:
                outcomes.append("skipped_existing")
            else:
                await cur.execute(
                    "UPDATE media_conversions SET file_argument = %(file_argument)s, declared_by = %(declared_by)s, "  # noqa: S608 -- constant fragment
                    f"declared_at = %(declared_at)s WHERE {_OF_PAIR} AND tool = %(tool)s",
                    row,
                )
                outcomes.append("updated")
        for conversion in conversions:
            if not conversion.is_default:
                continue
            row = conversion.model_dump()
            if overwrite:
                await _make_default(cur, row)
            else:
                await cur.execute(f"{_SET_DEFAULT} AND {_NONE_IS_DEFAULT}", row)
        for conversion in conversions:
            await cur.execute(_FILL_DEFAULT, conversion.model_dump())
    return outcomes


__all__ = [
    "DefaultConversions",
    "RestoreConversionOutcome",
    "conversions_naming",
    "declare_conversion",
    "every_conversion",
    "list_conversions",
    "read_defaults",
    "remove_conversion",
    "remove_conversions_of",
    "restore_conversions",
    "set_default_conversion",
]
