"""External identity/credential provider facets: accounts and connectors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from tai42_contract.access_control.identity import IdentityProvider
from tai42_contract.connectors.connect_ask import ConnectAskStep
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionFacts, ConnectionRefusal, ResolvedConnection
from tai42_contract.connectors.steps import ConnectionSteps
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
    """Registration of the installed connectors and their steps, and the reads of connections at the moment of use.

    The resolvers are the one place a connection is handed out: each refuses a connector the
    principal it resolves for may not use, and applies the one state rule (``connected`` used;
    ``expired`` refreshed and used, or refused where the refresh fails; ``revoked`` or ``error``
    refused, the refusal naming whose connection it is). Those for a principal raise
    :class:`~tai42_contract.connectors.errors.ConnectionRefusedByResolverError` with the text the
    person reads; those of an account and of an id, which need no principal bound, answer the text
    as a :class:`~tai42_contract.connectors.models.ConnectionRefusal`. A resolver's result lives no
    longer than the act that asked.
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
        the first :class:`~tai42_contract.connectors.connect_ask.ConnectAskHold` or
        :class:`~tai42_contract.connectors.connect_ask.ConnectAskConfirm` a step raises leaves the ask
        open, its text what the person reads. Any other raise fails the flow's request, the
        connection made and the ask open. Called at import by the module that needs the word, so
        every load registers it again.
        """
        ...

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        """Register what the plugin of ``connector_id`` does as a connection of it is made and let go of.

        Called at import by the connector's plugin, so every load registers them again. A connector
        with an ``external`` way needs an ``exchange`` step.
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

        A ``one`` connector: the principal's own connection holding their private slot, whatever its
        state, else the connector's shared one; ``connection`` is not read. A ``many`` connector:
        ``connection`` names one of the principal's own or the shared ones; absent, exactly one is
        chosen and several are refused naming them.
        """
        ...

    async def resolve_shared_connection(self, setting: str, connection_id: str) -> ResolvedConnection:
        """The connection ``setting`` names, which must be marked ``shared``.

        Refused with no execution identity bound, before any lookup.
        """
        ...

    async def resolve_named_connection(self, connection_id: str, principal: str) -> ResolvedConnection:
        """The connection a listing act names, which must be ``principal``'s own or a shared one."""
        ...

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        """The connection of the ``many`` connector ``connector_id`` made for the account ``account_identity``.

        ``None`` where the account has none.
        """
        ...

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        """The connection ``connection_id`` names, or ``None`` where none stands."""
        ...

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        """The non-secret facts of every connection of ``connector_id``, whoever owns it; no principal needed."""
        ...

    async def write_error(self, connection_id: str, text: str) -> None:
        """Write that the vendor refused the connection's credential: its state ``error`` with ``text``.

        The secrets are kept and the owner is told. A ``revoked`` connection takes no write
        (:class:`~tai42_contract.connectors.service.ConnectionConflictError`).
        """
        ...
