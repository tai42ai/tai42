"""The session kind's ownership registration: its records listed by owner and by id from the session table.

A session never changes owner and is enabled for its whole life, so its owner rewrite and its
``enabled`` write refuse. Its removal with its owner's account is its holder's act, asked for by its
``remove`` command. It is personal, so it registers no share route, no listing by sharee and no
sharing write.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC
from typing import Final, cast

from psycopg import sql
from psycopg.abc import Params, QueryNoTemplate
from tai42_contract.ownership import ExistenceQuery, OwnedKindRegistration, OwnedRecord, OwnedRecordRow, OwnerRewrite
from tai42_contract.sessions import SESSION_KIND, SessionRecord
from tai42_kit.ownership import records_to_remove

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.sessions.expire_now import remove_session_now
from tai42_skeleton.sessions.store import RECORD_COLUMNS, list_records, record_of

_NAMED_SQL: Final = sql.SQL("SELECT {columns} FROM sessions WHERE id = ANY(%s) ORDER BY id").format(
    columns=RECORD_COLUMNS
)

_OF_OWNERS_SQL: Final = sql.SQL(
    "SELECT {columns} FROM sessions WHERE (%(owners)s::text[] IS NULL OR owner = ANY(%(owners)s)) ORDER BY id"
).format(columns=RECORD_COLUMNS)


async def _records(statement: QueryNoTemplate, params: Params) -> list[tuple[str, SessionRecord]]:
    async with skeleton_reading(None) as conn:
        cursor = await conn.execute(statement, params)
        return [(record.id, record) for record in (record_of(row) for row in await cursor.fetchall())]


async def _list_by_owner(owner: str) -> list[OwnedRecordRow]:
    """``owner``'s sessions; under a restricted key the ones that key opened alone, all it reaches."""
    return [
        OwnedRecordRow(name=record.id, owner=record.owner, enabled=record.enabled)
        for record in await list_records(owner, key=restricted_identity(), state=None, agent=None)
    ]


async def _list_for_existence(query: ExistenceQuery) -> list[OwnedRecordRow]:
    owners = list(query.owners) if query.owners is not None else None
    return query.page(await _records(_OF_OWNERS_SQL, {"owners": owners}))


async def _rewrite_owner(move: OwnerRewrite, _record: OwnedRecord) -> None:
    raise ValueError(f"session {move.name}: a session's owner is never rewritten")


async def _write_enabled(name: str, _record: OwnedRecord, _enabled: bool) -> None:
    raise ValueError(f"session {name}: a session is enabled for its whole life")


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Have each session of ``names`` that is ``owner``'s removed by its holder, ended ones too; answer their ids.

    One already gone is answered with them.
    """
    leaving = records_to_remove(owner, names, await _records_named(names))
    for name, record in leaving.items():
        if record is not None:
            await remove_session_now(name, "account_ended")
    return list(leaving)


async def _records_named(names: Collection[str]) -> list[tuple[str, SessionRecord]]:
    return await _records(_NAMED_SQL, (sorted(set(names)),))


def _label(record: OwnedRecord) -> str:
    session = cast("SessionRecord", record)
    return f"{session.agent} · {session.opened_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def session_registration() -> OwnedKindRegistration:
    """The session kind's registration with the ownership registry."""
    return OwnedKindRegistration(
        kind=SESSION_KIND,
        list_by_owner=_list_by_owner,
        list_for_existence=_list_for_existence,
        rewrite_owner=_rewrite_owner,
        write_enabled=_write_enabled,
        records_named=_records_named,
        remove_with_owner=_remove_with_owner,
        label=_label,
    )


__all__ = ["session_registration"]
