"""The session kind's ownership registration: its records listed by owner and by id from the session table.

A session never changes owner and is enabled for its whole life, so its owner rewrite and its
``enabled`` write refuse; it goes with no account's removal (the retention removes an ended one).
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from tai42_contract.ownership import ExistenceQuery, OwnedKindRegistration, OwnedRecordRow, OwnerRewrite
from tai42_contract.sessions import SESSION_KIND, SessionRecord

from tai42_skeleton.sessions.store import RECORD_COLUMNS, record_of, sessions_read

_BY_OWNER_SQL: Final = f"SELECT {RECORD_COLUMNS} FROM sessions WHERE owner = %s ORDER BY id"  # noqa: S608 -- constant fragment

_NAMED_SQL: Final = f"SELECT {RECORD_COLUMNS} FROM sessions WHERE id = ANY(%s) ORDER BY id"  # noqa: S608 -- constant fragment

_OF_OWNERS_SQL: Final = (
    f"SELECT {RECORD_COLUMNS} FROM sessions "  # noqa: S608 -- constant fragment
    "WHERE (%(owners)s::text[] IS NULL OR owner = ANY(%(owners)s)) ORDER BY id"
)


async def _records(sql: str, params: object) -> list[tuple[str, SessionRecord]]:
    async with sessions_read() as conn:
        cursor = await conn.execute(sql, params)
        return [(record.id, record) for record in (record_of(row) for row in await cursor.fetchall())]


async def _list_by_owner(owner: str) -> list[OwnedRecordRow]:
    return [
        OwnedRecordRow(name=name, owner=record.owner, enabled=record.enabled)
        for name, record in await _records(_BY_OWNER_SQL, (owner,))
    ]


async def _list_for_existence(query: ExistenceQuery) -> list[OwnedRecordRow]:
    owners = list(query.owners) if query.owners is not None else None
    return query.page(await _records(_OF_OWNERS_SQL, {"owners": owners}))


async def _rewrite_owner(move: OwnerRewrite) -> None:
    raise ValueError(f"session {move.name}: a session's owner is never rewritten")


async def _write_enabled(name: str, enabled: bool) -> None:
    raise ValueError(f"session {name}: a session is enabled for its whole life")


async def _records_named(names: Collection[str]) -> list[tuple[str, SessionRecord]]:
    return await _records(_NAMED_SQL, (sorted(set(names)),))


def session_registration() -> OwnedKindRegistration:
    """The session kind's registration with the ownership registry."""
    return OwnedKindRegistration(
        kind=SESSION_KIND,
        list_by_owner=_list_by_owner,
        list_for_existence=_list_for_existence,
        rewrite_owner=_rewrite_owner,
        write_enabled=_write_enabled,
        records_named=_records_named,
    )


__all__ = ["session_registration"]
