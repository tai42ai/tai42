"""The session map: per ``(kind, name, key)`` — a record's kind and name and a fire's key — the session it goes to.

The lookup passes over an entry whose session has ended, is not owned by the principal the record's key now runs as,
or is not of the template the record's target names now: the key's next fire then opens a session of its own, and the
entry is rewritten to it in the open's write. An entry is removed with the session it names.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from tai42_contract.sessions import SessionOrigin, SessionOriginKind, SessionOriginRecord

from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.sessions.ended import has_ended
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.writes import SessionWrite

_ENTRY_SQL: Final = "SELECT session_id FROM session_map WHERE kind = %s AND name = %s AND key = %s"

_CLAIM_SQL: Final = (
    "INSERT INTO session_map (kind, name, key, session_id) VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (kind, name, key) DO UPDATE SET session_id = EXCLUDED.session_id"
)


@dataclass(frozen=True, slots=True)
class RecordKeyClaim:
    """A record's fire key a session is opened for: the map's key, and the ``origin`` the opened record carries."""

    kind: SessionOriginKind
    name: str
    key: str

    @property
    def origin(self) -> SessionOrigin:
        """The ``origin`` a session opened for the claim carries: the record and the key."""
        return SessionOrigin(record=SessionOriginRecord(kind=self.kind, name=self.name), key=self.key)


async def map_entry(kind: SessionOriginKind, name: str, key: str) -> str | None:
    """The session the entry of ``(kind, name, key)`` names, or ``None`` where the map holds none."""
    async with skeleton_reading(None) as conn:
        cursor = await conn.execute(_ENTRY_SQL, (kind, name, key))
        row = await cursor.fetchone()
    return None if row is None else str(row[0])


async def serving_session(claim: RecordKeyClaim, *, owner: str, agent: str) -> str | None:
    """The session the claim's key goes to: its entry's, unless that one ended or is not ``owner``'s of ``agent``."""
    session_id = await map_entry(claim.kind, claim.name, claim.key)
    if session_id is None:
        return None
    record = await read_record(session_id)
    if record is None or record.owner != owner or record.agent != agent or has_ended(record, datetime.now(UTC)):
        return None
    return record.id


async def claim_entry(write: SessionWrite, claim: RecordKeyClaim, session_id: str) -> None:
    """Point the claim's entry at ``session_id`` in ``write``: the open's insert."""
    await write.execute(_CLAIM_SQL, (claim.kind, claim.name, claim.key, session_id))


__all__ = ["RecordKeyClaim", "claim_entry", "map_entry", "serving_session"]
