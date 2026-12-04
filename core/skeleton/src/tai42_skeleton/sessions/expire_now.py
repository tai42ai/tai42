"""A session expired at once by a cause outside its lifetime: its deadline now, its cause, its ``expire`` command."""

from __future__ import annotations

from datetime import datetime

from tai42_contract.sessions import ExpiryCause, SessionRecord

from tai42_skeleton.sessions.ended import has_ended, state_read
from tai42_skeleton.sessions.store import read_record_on, sessions_read
from tai42_skeleton.sessions.writes import session_write


def _expired_for(record: SessionRecord, now: datetime, cause: ExpiryCause) -> bool:
    return state_read(record, now) == "expired" and record.expiry_cause == cause


async def session_expired_for(session_id: str, cause: ExpiryCause) -> bool:
    """Whether the session ``session_id`` stands expired for ``cause``, read at the database's clock."""
    async with sessions_read() as conn:
        record = await read_record_on(conn, session_id)
        if record is None:
            return False
        cursor = await conn.execute("SELECT now()")
        (now,) = await cursor.fetchone()
    return _expired_for(record, now, cause)


async def expire_session_now(session_id: str, cause: ExpiryCause) -> bool:
    """Expire the session ``session_id`` now for ``cause`` and write its ``expire`` command, in one transaction.

    The record's row is locked and read in it: ``True`` where the session stands expired for
    ``cause`` — by this call, or by an earlier one; ``False``, nothing written, where no session
    bears the id or it has ended otherwise.
    """
    async with session_write() as write:
        await write.lock_record(session_id)
        record = await read_record_on(write.conn, session_id)
        if record is None:
            return False
        now = await write.now()
        if has_ended(record, now):
            return _expired_for(record, now, cause)
        await write.set(session_id, expires_at=now, expiry_cause=cause)
        await write.write_command(session_id, "expire", {})
    return True


__all__ = ["expire_session_now", "session_expired_for"]
