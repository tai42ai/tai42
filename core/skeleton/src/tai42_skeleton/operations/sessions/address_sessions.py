"""The address -> session map of a conversation route whose agent target opens a session per address.

One entry per ``(route, address)`` names the session the address's messages go to. The lookup passes over an entry
whose session has ended or is not owned by the principal the route's key now runs as: the address's next message then
opens a session of its own, and the entry is rewritten to it in the open's write. An entry is removed with the session
it names.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from tai42_contract.sessions import SessionOrigin

from tai42_skeleton.sessions.ended import has_ended
from tai42_skeleton.sessions.store import read_record, sessions_read
from tai42_skeleton.sessions.writes import SessionWrite

_ENTRY_SQL: Final = "SELECT session_id FROM session_addresses WHERE route = %s AND address = %s"

_CLAIM_SQL: Final = (
    "INSERT INTO session_addresses (route, address, session_id) VALUES (%s, %s, %s) "
    "ON CONFLICT (route, address) DO UPDATE SET session_id = EXCLUDED.session_id"
)


@dataclass(frozen=True, slots=True)
class AddressClaim:
    """A route's address a session is opened for: the map's key, and the ``origin`` the record carries.

    ``address`` keys the map — the sender's address, or a linked person's mark so the person's addresses share one
    session —; ``origin`` names the route and the address whose message opened it.
    """

    route: str
    address: str
    origin: SessionOrigin


async def address_entry(route: str, address: str) -> str | None:
    """The session the entry of ``(route, address)`` names, or ``None`` where the map holds none."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_ENTRY_SQL, (route, address))
        row = await cursor.fetchone()
    return None if row is None else str(row[0])


async def address_session(claim: AddressClaim, owner: str) -> str | None:
    """The session the claim's address goes to: its entry's, unless that session ended or ``owner`` does not own it."""
    session_id = await address_entry(claim.route, claim.address)
    if session_id is None:
        return None
    record = await read_record(session_id)
    if record is None or record.owner != owner or has_ended(record, datetime.now(UTC)):
        return None
    return record.id


async def claim_address(write: SessionWrite, claim: AddressClaim, session_id: str) -> None:
    """Point the claim's entry at ``session_id`` in ``write``: the open's insert."""
    await write.execute(_CLAIM_SQL, (claim.route, claim.address, session_id))


__all__ = ["AddressClaim", "address_entry", "address_session", "claim_address"]
