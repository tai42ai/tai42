"""Write a connection's sharing: the deployment's shared one of its connector, or private again."""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord
from tai42_contract.connectors.store import ConnectionSlotTakenError, slot_of

from tai42_skeleton.connectors.providers.registry import get_connector, usable_connector
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import load_record_with_blob
from tai42_skeleton.connectors.store.redis_pg import token_store

from .making import slot_held
from .persist import _persist, beside_the_private_one_text, persist_claiming_its_slot
from .replacement import replace_shared_connection


async def write_sharing(shared: ConnectionFacts) -> str | None:
    """Store ``shared``'s ``visibility`` and ``shared_with`` on its stored record, under the connection lock.

    Answers the id of the connection the share replaced, ``None`` where it replaced none.

    Only the sharing fields move, and the slot with them. A record whose sharing already is
    ``shared``'s is answered unchanged: nothing is written. A share needs a connector its owner may
    use (:class:`~tai42_contract.connectors.errors.ConnectorOutOfReachError`); an unshare needs none.
    """
    async with connection_lock(shared.connection_id):
        record, started_blob = await load_record_with_blob(shared.connection_id, durable=True)
        if (record.visibility, record.shared_with) == (shared.visibility, shared.shared_with):
            return None
        sharing = {"visibility": shared.visibility, "shared_with": shared.shared_with}
        if shared.shared:
            return await _share(record, sharing, started_blob)
        await _unshare(record, sharing, started_blob)
        return None


async def _share(record: ConnectionRecord, sharing: dict[str, object], started_blob: bytes) -> str | None:
    """Write ``record`` shared; on a ``one`` connector it replaces the connection the deployment shares.

    That one is replaced first, lapsed or live (:func:`replace_shared_connection`); a share that
    loses the slot to another share meanwhile replaces that one in turn. Answers the id of the last one
    replaced.
    """
    entry = await usable_connector(record.connector_id, record.owner)
    single = slot_held(entry)
    updated = record.rewritten({**sharing, "single": single})
    replaced: str | None = None
    while True:
        if single:
            holder = await token_store().slot_holder(slot_of(updated))
            if holder is not None and await replace_shared_connection(
                holder.connection_id, sharer=updated.owner, noun=entry.descriptor.noun.one
            ):
                replaced = holder.connection_id
        try:
            await _persist(updated, expected_blob=started_blob)
        except ConnectionSlotTakenError:
            continue
        return replaced


async def _unshare(record: ConnectionRecord, sharing: dict[str, object], started_blob: bytes) -> None:
    """Write ``record`` its owner's private one, refused beside another they have of a ``one`` connector."""
    try:
        entry = get_connector(record.connector_id)
    except KeyError:
        noun, service = record.ownership_kind.noun.one, record.connector_display_name
    else:
        noun, service = entry.descriptor.noun.one, entry.display_name
    updated = record.rewritten({**sharing, "single": None if record.single is None else True})
    await persist_claiming_its_slot(updated, beside_the_private_one_text(noun, service), expected_blob=started_blob)
