"""The listing inside a connection's act: the managed entries of the sub-services it enables, listed with it.

A connect's completion, a reconnect's and the sub-services act give a connection a new credential or a
changed set of enabled sub-services; each then lists, as the acting principal and with that
connection, the item's managed entry of every sub-service the connection enables, keeps the answers,
and binds the listed entries on every worker from the kept listings (a ``bind_listed_mcps`` fleet op).
A failed listing fails that entry alone, never the act.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectionRecord

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.app.bus.ops import BindListedMcps
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.service.managed_entries import managed_title


async def list_the_acts_entries(record: ConnectionRecord, item: str) -> None:
    """List the managed entries of ``item`` for the sub-services ``record`` enables, with ``record``, then bind them.

    The listed entries are bound on every worker from their kept listings; the record is already
    persisted, so the siblings are asked even when this worker's bind fails, and that failure then
    raises :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError`.
    """
    titles = [managed_title(item, sub_service) for sub_service in record.enabled_sub_services]
    listed = await tai42_app.admin.list_entries_with_connection(titles, record.connection_id, acting_principal())
    if not listed:
        return
    await _svc.broadcast(
        BindListedMcps(op="bind_listed_mcps", titles=listed),
        None,
        lambda: reload_gate.run(lambda: tai42_app.admin.bind_listed_mcps(listed), reimports=False),
        publish_on_local_failure=(Exception,),
    )
