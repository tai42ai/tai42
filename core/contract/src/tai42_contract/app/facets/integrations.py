"""External identity/credential provider facets: accounts and connectors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from tai42_contract.access_control.identity import IdentityProvider
from tai42_contract.connectors.connect_ask import ConnectAskStep
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.store import ConnectorTokenStore

if TYPE_CHECKING:
    from starlette.requests import Request


@runtime_checkable
class AppAccounts(Protocol):
    """Read access to the CURRENT epoch's live identity/accounts provider instances.

    An accounts-provider plugin ships login routes that need the SAME provider instance
    the epoch built and probed (its resolved config, cached discovery/JWKS, injected
    settings). Rather than a module-level holder — which a failed epoch build would
    leave pointing at a half-built generation — the plugin's routes resolve the live
    instance here. The contract exposes only this read; the runtime forwards it to the
    current epoch, so the contract never learns about epochs.
    """

    def active_provider(self, name: str) -> IdentityProvider | None:
        """The provider the CURRENT epoch instantiated under ``name``, or ``None`` when none is active.

        An ``AccountsProvider`` is an ``IdentityProvider``. ``None`` means no provider is
        active under that name — the name is not configured, or a build is mid-flight.
        """
        ...

    def authenticated_credential(self, request: Request) -> str | None:
        """The raw credential the access-control gate authenticated ``request`` with.

        When a request presents several credentials, this is the one that verified, not
        merely the first presented. ``None`` when the request is unauthenticated or access
        control is off.
        """
        ...


@runtime_checkable
class AppConnectors(Protocol):
    """Registration of the installed connectors and the resolution of a connection at the moment of use.

    The three resolvers are the one place a connection is handed out: each refuses a connector no
    installed item ships, applies the one state rule (``connected`` used; ``expired`` refreshed and
    used, or refused where the refresh fails; ``revoked`` or ``error`` refused, the refusal naming
    whose connection it is), and raises
    :class:`~tai42_contract.connectors.errors.ConnectionRefusedByResolverError` with the text the
    person reads. Their result lives no longer than the act that asked.
    """

    def register_connector(self, entry: InstalledConnector) -> None:
        """Register an installed item's connector.

        Called for every manifest ``connectors`` entry at boot/reload (a connector is pure data, so
        this is a plain call, not a decorator).
        """
        ...

    def register_connect_ask_step(self, step: ConnectAskStep) -> None:
        """Register a step a session's connect ask waits on before it is answered.

        Every connect flow that names a connect ask calls the steps in registration order, each under
        the flow's principal with the connection as written and the ask, once the connection is made;
        the first :class:`~tai42_contract.connectors.connect_ask.ConnectAskHold` a step raises holds
        the answer, its text what the person reads. Any other raise fails the flow's request, the
        connection made and the ask open. Called at import by the module that needs the word, so
        every load registers it again.
        """
        ...

    @property
    def token_store(self) -> ConnectorTokenStore:
        """The connection store (single-namespace, keyed by ``connection_id``)."""
        ...

    async def resolve_connection(
        self, connector_id: str, principal: str, connection: str | None = None
    ) -> ResolvedConnection:
        """``principal``'s connection of ``connector_id``.

        A ``one`` connector: the principal's own (private) connection, whatever its state, else the
        deployment's shared one; ``connection`` is not read. A ``many`` connector: ``connection``
        names one of the principal's own or the shared ones; absent, exactly one is chosen and
        several are refused naming them.
        """
        ...

    async def resolve_shared_connection(self, setting: str, connection_id: str) -> ResolvedConnection:
        """The connection ``setting`` names, which must be marked ``shared``.

        Refused with no execution identity bound, before any lookup.
        """
        ...

    async def resolve_named_connection(self, connection_id: str, principal: str) -> ResolvedConnection:
        """The connection a listing act names, which must be ``principal``'s own or the deployment's shared one."""
        ...
