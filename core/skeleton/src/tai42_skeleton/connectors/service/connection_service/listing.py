"""The listing inside a connection's act: the mounted servers of the sub-services it enables, listed with it.

A connect's completion, a reconnect's and the sub-services act give a connection a new credential or a
changed set of enabled sub-services; each then lists, as the acting principal and with that
connection, the connector's server of every sub-service the connection enables, keeps the answers,
and binds the listed servers on every worker from the kept listings (a ``bind_listed_mcps`` fleet op).
The servers of a connector whose owner's write alone lists them are left out of every one of these.
A failed listing fails that server alone, never the act; one that outlasts the act's wait goes on, and its
server is then bound the same way (:func:`bind_on_every_worker`). :func:`list_tools_again` is the same listing
asked for by itself.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectionRecord

from tai42_skeleton.app.bus.ops import BindListedMcps
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, usable_connector
from tai42_skeleton.connectors.runtime.resolver import resolve_named_connection
from tai42_skeleton.connectors.service import connection_service as _svc


async def list_the_acts_entries(record: ConnectionRecord, connector: ConnectorEntry) -> None:
    """List ``connector``'s servers of the sub-services ``record`` enables, with ``record``, then bind them.

    The listed servers are bound on every worker from their kept listings; the record is already
    persisted, so the siblings are asked even when this worker's bind fails, and that failure then
    raises :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError`.
    """
    await _list_and_bind(record.connection_id, record.enabled_sub_services, connector, acting_principal())


async def list_tools_again(connection_id: str, principal: str) -> None:
    """List and bind the servers of the connection ``connection_id`` as an act on it does, nothing of it changed.

    For a ``principal`` who may use the connection; any other, and a connection that cannot be used as it
    stands, is refused with the resolver's text
    (:class:`~tai42_contract.connectors.errors.ConnectionRefusedByResolverError`).
    """
    resolved = await resolve_named_connection(connection_id, principal)
    entry = await usable_connector(resolved.connector_id, principal)
    await _list_and_bind(resolved.id, resolved.enabled_sub_services, entry, principal)


async def _list_and_bind(
    connection_id: str, sub_services: Sequence[str], connector: ConnectorEntry, principal: str | None
) -> None:
    if connector.listed_by_its_write:
        return
    titles = [mounted_title(connector.descriptor, sub_service) for sub_service in sub_services]
    listed = await tai42_app.admin.list_entries_with_connection(titles, connection_id, principal)
    if listed:
        await bind_on_every_worker(listed)


async def bind_on_every_worker(titles: list[str]) -> None:
    """Bind the servers ``titles`` from their kept listings, on this worker and on every other."""
    await _svc.broadcast(
        BindListedMcps(op="bind_listed_mcps", titles=titles),
        None,
        lambda: reload_gate.run(lambda: tai42_app.admin.bind_listed_mcps(titles), reimports=False),
        publish_on_local_failure=(Exception,),
    )
