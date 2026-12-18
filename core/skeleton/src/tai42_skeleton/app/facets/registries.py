"""The provider/registry facades: ``app.agents``, ``agent_kinds``, ``backends``, ``sandboxes``, ``storage``, peers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.connectors.connect_ask_steps import register_connect_ask_step
from tai42_skeleton.extensions.registry import extension_name
from tai42_skeleton.sessions.kind_registry import installed_kind, kind_item, register_agent_kind
from tai42_skeleton.template.reads import template_reads

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager
    from typing import Any, TypeVar

    from fastmcp.tools.base import Tool
    from starlette.requests import Request
    from tai42_contract.access_control.identity import IdentityProvider
    from tai42_contract.agent import Agent
    from tai42_contract.agent_kinds import AgentKind
    from tai42_contract.backend import Backend
    from tai42_contract.connectors.connect_ask import ConnectAskStep
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.models import ResolvedConnection
    from tai42_contract.connectors.store import ConnectorTokenStore
    from tai42_contract.extensions import ExtensionKind
    from tai42_contract.manifest import ExtensionElement
    from tai42_contract.monitoring import Monitoring
    from tai42_contract.sandbox import Sandbox, SandboxPolicy
    from tai42_contract.storage import Storage
    from tai42_contract.template import ImageReference, TemplateEviction
    from tai42_contract.tools import JqLibraryReferee, TemplateDeleteReferee
    from tai42_contract.webhooks import WebhookVerifier

    from tai42_skeleton.template import ResourceManager

    _AgentT = TypeVar("_AgentT", bound=Agent)


class AgentsFacet(_Facet):
    """``app.agents`` — agent registration + lookup (``AppAgents``)."""

    def agent(
        self, name: str, tags: set[str] | None = None, meta: dict[str, Any] | None = None
    ) -> Callable[[type[_AgentT]], type[_AgentT]]:
        """Decorator registering an agent class under ``name`` with optional ``tags``/``meta``."""
        return self._app._agent_binding.agent(name, tags, meta)

    def get_agent(self, name: str) -> Agent:
        """The agent registered under ``name``."""
        return self._app._agent_binding.get_agent(name)

    def all_agents(self) -> dict[str, Agent]:
        """Every registered agent, keyed by name."""
        return self._app._agent_binding.all_agents()


class AgentKindsFacet(_Facet):
    """``app.agent_kinds`` — agent-kind registration + lookup (``AppAgentKinds``)."""

    def register(self, kind: AgentKind) -> None:
        """Register ``kind`` with the item packaged beside its class; a refused declaration raises."""
        register_agent_kind(kind, kind_item(kind))

    def get(self, name: str) -> AgentKind | None:
        """The installed kind ``name``, or ``None``."""
        installed = installed_kind(name)
        return None if installed is None else installed.kind


class BackendsFacet(_Facet):
    """``app.backends`` — backend registration (``AppBackends``)."""

    def register_backend(self, cls: type | None = None) -> Callable[..., Any]:
        """Register the process's backend class (or return the decorator when called bare)."""
        return self._app._backend_holder.register_backend(cls)

    @property
    def backend(self) -> Backend | None:
        """The registered backend, or ``None`` when none is registered."""
        return self._app._backend_holder.backend


class SandboxesFacet(_Facet):
    """``app.sandboxes`` — sandbox registration, the acquisition chokepoint, and the resolved-policy read.

    Implements ``AppSandboxes``.
    """

    def register_sandbox(self, cls: type[Sandbox]) -> type[Sandbox]:
        """Register ``cls`` as the sandbox provider and return it."""
        return self._app._sandbox_holder.register_sandbox(cls)

    @property
    def sandbox(self) -> Sandbox | None:
        """The registered provider, or ``None`` — status/introspection ONLY.

        Never gate execution on this nullable read; acquire through
        :meth:`require_sandbox`.
        """
        return self._app._sandbox_holder.sandbox

    def require_sandbox(self) -> Sandbox:
        """The ONE raising acquisition chokepoint every consumer reaches.

        Returns the registered provider or raises ``SandboxUnavailableError`` when none
        is registered.
        """
        return self._app._sandbox_holder.require()

    def sandbox_policy(self) -> SandboxPolicy:
        """The skeleton-resolved :class:`SandboxPolicy`.

        The SAME value the holder binds to the kit at provider registration, read through
        the ONE shared resolver so the bound policy and this read can never diverge.
        Available REGARDLESS of whether a provider is registered (it reads operator
        config, not a provider).
        """
        from tai42_skeleton.sandbox.policy import resolve_sandbox_policy

        return resolve_sandbox_policy()


class StorageFacet(_Facet):
    """``app.storage`` — storage provider registration + the resource manager layered on it (``AppStorage``)."""

    def register_storage(self, cls: type[Storage] | None = None) -> Callable[..., Any]:
        """Register the storage provider class (or return the decorator when called bare)."""
        return self._app._register_storage(cls)

    @property
    def provider(self) -> Storage | None:
        """The registered storage provider, or ``None`` while dead by default.

        The read-only counterpart to :meth:`register_storage`, mirroring
        :attr:`BackendsFacet.backend`: the storage doors report identity + serve
        CRUD off this instance, answering ``None`` as the honest empty state
        rather than fabricating a default provider.
        """
        return self._app._storage_registry.provider

    @property
    def resource_manager(self) -> ResourceManager:
        """The resource manager layered on the registered storage provider.

        Loads/renders manifest-stored resources (by id, url, or raw file — text or
        media); accessing it before a storage provider is registered raises when a
        stored resource is first touched.
        """
        return self._app._resource_manager

    async def resolve_image(self, source: str | bytes) -> ImageReference:
        """Resolve a stored id, a data URI, raw bytes or a public URL to an addressable image with its asserted mime."""
        return await self._app._resource_manager.resolve_image(source)

    def on_template_evicted(self, func: Callable[[TemplateEviction], Any]) -> Callable[[TemplateEviction], Any]:
        """Register a synchronous handler called after the template store drops cached content in this process."""
        return self._app._on_template_evicted(func)

    def template_reads(self) -> AbstractContextManager[set[str]]:
        """Record, into the yielded set, the id of every stored template a render in the block resolves or probes."""
        return template_reads()

    def register_template_delete_referee(self, referee: TemplateDeleteReferee) -> None:
        """Register a referee consulted before a stored object is deleted; a double registration raises."""
        self._app._template_delete_referee_registry.register(referee)

    def register_jq_library_referee(self, referee: JqLibraryReferee) -> None:
        """Register a referee consulted before every jq library write; a double registration raises."""
        self._app._jq_library_referee_registry.register(referee)


class MonitoringFacet(_Facet):
    """``app.monitoring`` — monitoring backend registration (``AppMonitoring``)."""

    def register_monitoring(self, builder: Callable[..., Any] | None = None) -> Callable[..., Any]:
        """Register the monitoring backend builder (or return the decorator when called bare)."""
        from tai42_skeleton.monitoring import register_monitoring

        return register_monitoring(builder)

    @property
    def active(self) -> Monitoring:
        """The active monitoring backend (the no-op default until a plugin installs a real one)."""
        from tai42_skeleton.monitoring import get_monitoring

        return get_monitoring()


class ExtensionsFacet(_Facet):
    """``app.extensions`` — extension registration + listing (``AppExtensions``), and the dry-run combo check.

    The check (:meth:`check_combo`) binds a combo over a base its caller hands it; the bases the
    live serving generation serves are read through :meth:`served_bases`.
    """

    def extension(
        self,
        f: Callable | None = None,
        *,
        kind: ExtensionKind,
        name: str | None = None,
        requires_body_locality: bool = False,
        pauses: bool = False,
        declares_output_schema: bool = False,
        config_schema: dict[str, Any] | None = None,
    ) -> Callable[..., Any]:
        """Register an extension of ``kind`` (or return the decorator when called bare)."""
        return self._app._extension_registry.extension(
            f,
            kind=kind,
            name=name,
            requires_body_locality=requires_body_locality,
            pauses=pauses,
            declares_output_schema=declares_output_schema,
            config_schema=config_schema,
        )

    def declares_output_schema(self, element: ExtensionElement) -> bool:
        """Whether the extension of combo ``element`` declares the wrapped tool's output shape; unknown raises."""
        return self._app._extension_registry.declares_output_schema(element)

    def available_extensions(self) -> list[dict[str, Any]]:
        """Every registered extension as ``{"name", "kind", "multiple", "config_schema"}``."""
        return self._app._extension_registry.available_extensions()

    def validate_combo(self, combo: Sequence[ExtensionElement]) -> None:
        """Validate one extension combo against the LIVE registry.

        Rejects an unknown extension name and a combo carrying two extensions of a
        non-stackable kind. A combo element is an extension name or a
        ``{"name", "config"}`` mapping — validation keys on the name. Raises
        :class:`~tai42_skeleton.exceptions.exceptions.TaiValidationError` on the first
        violation (the shape both the presets and the tool-extensions routes validate a
        combo through before any persist).
        """
        registry = self._app._extension_registry
        available = {entry["name"] for entry in registry.available_extensions()}
        names = [extension_name(element) for element in combo]
        unknown = sorted(name for name in names if name not in available)
        if unknown:
            from tai42_skeleton.exceptions.exceptions import TaiValidationError

            raise TaiValidationError(f"unknown extension(s): {', '.join(unknown)}")
        registry.validate(combo)

    async def served_bases(self) -> dict[str, Tool]:
        """Every tool the LIVE serving generation serves, by name, as its bind registered it.

        The registered object, not the client-shaped listing, because the dry run binds over the
        same object the bind after a reload binds over.
        """
        return await self._app._live_serving_core._tool_binding.served_bases()

    def check_combo(self, tool: str, combo: Sequence[ExtensionElement], *, base: Tool | None) -> None:
        """Dry-run bind one extension combo on ``tool`` against the LIVE registry; nothing is mounted or stored.

        ``base`` is the tool the combo binds over; ``None`` is a tool the live server does not serve,
        which leaves the rest to the bind after the reload. Raises
        :class:`~tai42_skeleton.tools.binding.errors.ExtensionComboRefusedError` with the refusal text.
        """
        self._app._live_serving_core._tool_binding.check_combo(tool, combo, base=base)


class WebhookVerifiersFacet(_Facet):
    """``app.webhook_verifiers`` — webhook-verifier registration + lookup (``AppWebhookVerifiers``)."""

    def register(self, name: str, verifier: WebhookVerifier) -> None:
        """Register ``verifier`` under ``name``."""
        return self._app._webhook_verifier_registry.register(name, verifier)

    def get(self, name: str) -> WebhookVerifier:
        """The webhook verifier registered under ``name``."""
        return self._app._webhook_verifier_registry.get(name)

    def names(self) -> list[str]:
        """The sorted names of every registered verifier — the catalog the bind form offers.

        Offered instead of free text; empty when no verifier lifecycle module is loaded.
        """
        return self._app._webhook_verifier_registry.names()


class ConnectorsFacet(_Facet):
    """``app.connectors`` — the installed connectors' registration, the store and the resolvers (``AppConnectors``)."""

    def register_connector(self, entry: InstalledConnector) -> None:
        """Register an installed item's connector."""
        return self._app._register_connector(entry)

    def register_connect_ask_step(self, step: ConnectAskStep) -> None:
        """Register a step a session's connect ask waits on before it is answered."""
        register_connect_ask_step(step)

    @property
    def token_store(self) -> ConnectorTokenStore:
        """The connection store."""
        return self._app._token_store

    async def resolve_connection(
        self, connector_id: str, principal: str, connection: str | None = None
    ) -> ResolvedConnection:
        """``principal``'s connection of ``connector_id`` under the one state rule."""
        return await self._app._resolve_connection(connector_id, principal, connection)

    async def resolve_shared_connection(self, setting: str, connection_id: str) -> ResolvedConnection:
        """The shared connection ``setting`` names; refused with no execution identity bound."""
        return await self._app._resolve_shared_connection(setting, connection_id)

    async def resolve_named_connection(self, connection_id: str, principal: str) -> ResolvedConnection:
        """The connection a listing act names, ``principal``'s own or the deployment's shared one."""
        return await self._app._resolve_named_connection(connection_id, principal)


class AccountsFacet(_Facet):
    """``app.accounts`` — read access to the current epoch's live provider instances (``AppAccounts``)."""

    def active_provider(self, name: str) -> IdentityProvider | None:
        """The current live epoch's provider named ``name``, or ``None`` when absent."""
        # Resolve the CURRENT (live) epoch's provider, never the generation under
        # construction — a failed build's provider instances must never bind into a
        # surviving epoch's memoized verifier (the zero-mutation invariant). See
        # ``TaiMCP._live_serving_core``.
        return self._app._live_serving_core.active_auth_providers.get(name)

    def authenticated_credential(self, request: Request) -> str | None:
        """The raw credential the access-control gate verified for ``request``, or ``None``.

        The gate places a :class:`~tai42_skeleton.access_control.user.TaiUser` carrying the
        verified token in the request scope; any other scope user (unauthenticated, or
        access control off) has no verified credential.
        """
        user = request.scope.get("user")
        if isinstance(user, TaiUser):
            return user.token.token
        return None
