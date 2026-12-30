"""The app's connectors facet — the ``app.connectors`` namespace, in its own module like ``app.channels``.

Forwards to the connector registry, the plugins' steps, the connection store, the resolvers and the
connection service's error write.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.connectors import connect_ask_steps, connection_steps
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.store import token_store

if TYPE_CHECKING:
    from tai42_contract.connectors.connect_ask import ConnectAskStep
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.models import ConnectionFacts, ConnectionRefusal, ResolvedConnection
    from tai42_contract.connectors.steps import ConnectionSteps
    from tai42_contract.connectors.store import ConnectorTokenStore


class ConnectorsFacet:
    """``app.connectors`` — the installed connectors and their steps, and the connections in use (``AppConnectors``)."""

    __slots__ = ()

    def register_connector(self, entry: InstalledConnector) -> None:
        """Register an installed item's connector."""
        registry.register_connector(entry)

    def register_connect_ask_step(self, step: ConnectAskStep) -> None:
        """Register a step a session's connect ask waits on before it is answered."""
        connect_ask_steps.register_connect_ask_step(step)

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        """Register what the plugin of ``connector_id`` does as a connection of it is made and let go of."""
        connection_steps.register_connection_steps(connector_id, steps)

    @property
    def token_store(self) -> ConnectorTokenStore:
        """The connection store."""
        return token_store()

    async def resolve_connection(
        self, connector_id: str, principal: str, connection: str | None = None
    ) -> ResolvedConnection:
        """``principal``'s connection of ``connector_id`` under the one state rule."""
        return await resolver.resolve_connection(connector_id, principal, connection)

    async def resolve_shared_connection(self, setting: str, connection_id: str) -> ResolvedConnection:
        """The shared connection ``setting`` names; refused with no execution identity bound."""
        return await resolver.resolve_shared_connection(setting, connection_id)

    async def resolve_named_connection(self, connection_id: str, principal: str) -> ResolvedConnection:
        """The connection a listing act names, ``principal``'s own or the deployment's shared one."""
        return await resolver.resolve_named_connection(connection_id, principal)

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        """The connection of the ``many`` connector ``connector_id`` made for ``account_identity``."""
        return await resolver.resolve_by_account(connector_id, account_identity)

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        """The connection ``connection_id`` names, or ``None`` where none stands."""
        return await resolver.resolve_by_id(connection_id)

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        """The non-secret facts of every connection of ``connector_id``."""
        return await resolver.list_connections(connector_id)

    async def write_error(self, connection_id: str, text: str) -> None:
        """Write that the vendor refused the connection's credential, ``text`` its cause."""
        # The connection service's modules import the app.
        from tai42_skeleton.connectors.service import connection_service

        await connection_service.write_error(connection_id, text)
