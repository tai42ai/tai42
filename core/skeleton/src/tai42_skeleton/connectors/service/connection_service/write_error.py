"""Write on a connection that its vendor refused the credential, and tell its owner."""

from __future__ import annotations

from tai42_contract.connectors.service import ConnectionConflictError

from tai42_skeleton.access_control.write_audience import addressee_of
from tai42_skeleton.channels.notifications_sink import record_notification
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import load_record_with_blob

from .ownership import connection_label
from .persist import _persist


async def write_error(connection_id: str, text: str) -> None:
    """Write the connection ``connection_id``'s state ``error`` with ``text``, its secrets kept, under its lock.

    A ``revoked`` connection takes no write. The owner is told by one notification per write.
    """
    async with connection_lock(connection_id):
        record, started_blob = await load_record_with_blob(connection_id, durable=True)
        if record.state == "revoked":
            raise ConnectionConflictError(f"connection {connection_id} is revoked")
        await _persist(record.rewritten({"state": "error", "state_text": text}), expected_blob=started_blob)
    await record_notification(f"{connection_label(record)}: {text}", address=await addressee_of(record.owner))
