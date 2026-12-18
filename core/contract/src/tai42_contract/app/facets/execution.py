"""Compute/registration provider facets: agents, backends, sandboxes, storage, extensions."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, overload, runtime_checkable

from tai42_contract.agent import Agent
from tai42_contract.backend import Backend
from tai42_contract.extensions import ExtensionKind
from tai42_contract.sandbox import Sandbox, SandboxPolicy
from tai42_contract.storage import Storage
from tai42_contract.template import ImageReference
from tai42_contract.template.eviction import TemplateEviction

if TYPE_CHECKING:
    from tai42_contract.tools import JqLibraryReferee, TemplateDeleteReferee

_AgentT = TypeVar("_AgentT", bound=Agent)
_StorageT = TypeVar("_StorageT", bound=Storage)


@runtime_checkable
class AppAgents(Protocol):
    """The agent-provider namespace (``app.agents``)."""

    def agent(
        self, name: str, tags: set[str] | None = None, meta: dict[str, Any] | None = None
    ) -> Callable[[type[_AgentT]], type[_AgentT]]:
        """Register an :class:`Agent` subclass under ``name`` and auto-register its JSON ``run`` tool.

        ``tags`` are the run tool's native tags, set on its constructed tool object.
        ``meta`` is generic registration metadata threaded onto the same constructed
        run-tool object (naming no consumer concept — a registrant attaches any key of
        :mod:`tai42_contract.tools.meta`, e.g. ``TOOL_META_CRASH_RESUME``, which the
        run-dispatch seam reads). The
        decorator returns the class unchanged, so the decorated symbol keeps its
        concrete subclass type.
        """
        ...

    def get_agent(self, name: str) -> Agent:
        """Fetch a registered agent instance by name; raise if missing."""
        ...

    def all_agents(self) -> dict[str, Agent]:
        """Return every registered agent keyed by registration name.

        The result is a shallow copy, so a caller iterating it cannot mutate the live registry. The preset
        bind kernel reads the keys to detect an agent base (the run tool binds under the registration name).
        """
        ...


@runtime_checkable
class AppBackends(Protocol):
    """The backend-provider namespace (``app.backends``)."""

    def register_backend(
        self, cls: type[Backend] | None = None
    ) -> Callable[[type[Backend]], type[Backend]] | type[Backend]:
        """Register the :class:`Backend` provider; usable bare or as a decorator factory."""
        ...

    @property
    def backend(self) -> Backend | None:
        """The registered backend provider, or ``None`` when none is registered."""
        ...


@runtime_checkable
class AppSandboxes(Protocol):
    """The sandbox-provider namespace (``app.sandboxes``)."""

    def register_sandbox(self, cls: type[Sandbox]) -> type[Sandbox]:
        """Register the :class:`Sandbox` provider (decorator form, returning the class unchanged).

        One provider backs the slot; a second registration is a conflict the runtime rejects loudly.
        """
        ...

    @property
    def sandbox(self) -> Sandbox | None:
        """The registered provider, or ``None`` — status/introspection ONLY.

        Never gate execution on this nullable read; acquire through :meth:`require_sandbox`, the every-door
        guarantee (a ``None`` property is how per-consumer checks drift).
        """
        ...

    def require_sandbox(self) -> Sandbox:
        """Return the registered provider from the ONE raising acquisition chokepoint.

        Raise :class:`~tai42_contract.sandbox.SandboxUnavailableError` (naming the manifest's
        ``sandbox_module``) when none is registered. EVERY consumer acquires through here.
        """
        ...

    def sandbox_policy(self) -> SandboxPolicy:
        """Return the skeleton-resolved :class:`~tai42_contract.sandbox.SandboxPolicy`.

        This is the plugin-reachable READ of the SAME policy the skeleton binds to the kit at the
        session-create chokepoint.

        Available REGARDLESS of whether a provider is registered (it reads operator
        config, not a provider). Mirrors the ``ask`` / ``resolve_connection_auth``
        facade accessors that let an in-process plugin read a skeleton-resolved value
        without importing the skeleton; a consumer building a policied spec reads the
        network default and ``scrub_transcript`` here. Implemented in the skeleton,
        which resolves the policy once and returns the SAME value it binds to the kit.
        """
        ...


@runtime_checkable
class AppStorage(Protocol):
    """The storage-provider namespace (``app.storage``)."""

    @overload
    def register_storage(self, cls: type[_StorageT]) -> type[_StorageT]: ...
    @overload
    def register_storage(self, cls: None = None) -> Callable[[type[Storage]], type[Storage]]: ...
    def register_storage(
        self, cls: type[Storage] | None = None
    ) -> Callable[[type[Storage]], type[Storage]] | type[Storage]:
        """Register the :class:`Storage` provider; usable bare or as a decorator factory."""
        ...

    @property
    def resource_manager(self) -> Any:
        """The active resource manager (impl type; loads/renders content over storage).

        Its ``render_templated_text(text, locale)`` raises a
        :class:`~tai42_contract.template.TemplateRenderError` for a templated text that cannot be
        rendered as authored and lets every other failure propagate as itself.
        """
        ...

    async def resolve_image(self, source: str | bytes) -> ImageReference:
        """Resolve a stored id, a data URI, raw bytes or a public URL to an addressable image with its asserted mime.

        A non-image or a path outside the store raises ``ValueError``.
        """
        ...

    def on_template_evicted(self, func: Callable[[TemplateEviction], Any]) -> Callable[[TemplateEviction], Any]:
        """Register a handler called, synchronously and in this process, after the template store drops cached content.

        Called on the process that wrote or deleted a template, on every bus member applying
        the fleet's template eviction, and on a whole-cache clear. A handler that raises
        propagates to the dropping call. A decorator: returns ``func``.
        """
        ...

    def template_reads(self) -> AbstractContextManager[set[str]]:
        """Record, into the yielded set, the id of every stored template a render inside the block resolves or probes.

        A by-id render's whole locale fallback chain and every ``{% include %}`` /
        ``{% extends %}`` / ``{% import %}`` target, at any depth. Blocks nest; each records.
        """
        ...

    def mark_not_backed_up(self, prefix: str) -> None:
        """Declare that every object under ``prefix`` is left out of backups.

        ``prefix`` is a canonical directory key followed by ``/``; any other value raises
        ``ValueError``. Declaring the same prefix again is a no-op. Declarations last one
        serving epoch: declare from a startup handler and a reload handler, like a rename
        referee.
        """
        ...

    def not_backed_up_prefixes(self) -> frozenset[str]:
        """The prefixes declared through :meth:`mark_not_backed_up` in this epoch."""
        ...

    def mark_unlisted(self, prefix: str) -> None:
        """Declare that every object under ``prefix`` is left out of the storage and template listings.

        An unlisted object is still read, downloaded, stat-ed and deleted by its id.
        ``prefix`` follows the same rule as ``mark_not_backed_up``, and declarations
        last one serving epoch.
        """
        ...

    def unlisted_prefixes(self) -> frozenset[str]:
        """The prefixes declared through :meth:`mark_unlisted` in this epoch."""
        ...

    def register_template_delete_referee(self, referee: TemplateDeleteReferee) -> None:
        """Register a :data:`~tai42_contract.tools.TemplateDeleteReferee` consulted before a stored-template delete.

        A referee is asked nothing: it answers every stored template id its owner's rows
        name, each with one :class:`~tai42_contract.tools.ReferenceHolder` per place that
        names it, ``{}`` for none, and changes nothing. A delete is refused, naming the
        holders, when it removes a held id or an id a held text includes, extends or
        imports at any depth. A referee that cannot answer raises, and the delete fails.
        Registering the same referee object twice raises loudly.
        """
        ...

    def register_jq_library_referee(self, referee: JqLibraryReferee) -> None:
        """Register a :data:`~tai42_contract.tools.JqLibraryReferee` consulted before every jq library write.

        Called with the library the write would produce pinned as the current library and every
        file the write names (a file named with its stored text included), a referee answers one
        line per stored jq program it owns that the jq compile check refuses against that library, ``[]`` for
        none, and changes nothing. Any line refuses the write and every line is named. A referee
        that cannot answer raises, and the write fails. Registering the same referee object twice raises loudly.
        """
        ...


@runtime_checkable
class AppExtensions(Protocol):
    """The tool-extension provider namespace (``app.extensions``)."""

    def extension(
        self,
        f: Callable[..., Any] | None = None,
        *,
        kind: ExtensionKind,
        name: str | None = None,
        requires_body_locality: bool = False,
        pauses: bool = False,
        declares_output_schema: bool = False,
        config_schema: dict[str, Any] | None = None,
    ) -> Callable[..., Any]:
        """Register a tool-extension factory under ``name`` (default: the function's own name).

        Usable bare or with arguments. ``requires_body_locality`` marks an extension whose wrapper only works
        in the process running the tool body it wraps — e.g. a proxy layer that
        routes the body's egress through a task-scoped contextvar, visible only
        where the body executes. The flag is stored as registration metadata the
        apply site reads to order a stacked combo: a locality-requiring
        extension must bind INSIDE any execution-relocating extension
        (``ExtensionKind.relocates_execution``), so its wrapper travels with the
        body to the worker. Bound outside a relocating layer, the wrapper stays
        behind in the submitting process and silently does not apply.

        ``pauses`` marks an extension every branch of which can pause, whatever its base
        declares (an extension that re-dispatches other tools and passes their park
        through); see ``AppTools.pauses``.

        ``declares_output_schema``: this extension declares the wrapped tool's output shape (its
        JSON Schema), so a preset over a tool carrying it may not also set ``output_schema``.

        ``config_schema`` is the JSON Schema (draft 2020-12, root ``"type": "object"``) of the
        settings a combo element passes to the factory's ``config`` parameter. A factory that takes
        ``config`` must declare it, and a factory without ``config`` must not; registration refuses
        either mismatch and a schema that breaks the JSON Schema rules. Every element's settings are
        checked against it before the factory runs, and an extension without one accepts no settings.
        The server calls the factory at every bind, and once more for every manifest or preset write
        naming the combo, to check it before storing; that branch is discarded. A factory may raise to
        refuse its inputs; whatever else it does when called must be repeatable and must not depend on
        the branch being served.
        """
        ...

    def available_extensions(self) -> list[dict[str, Any]]:
        """List registered extensions as ``[{"name", "kind", "multiple", "config_schema"}]``.

        ``multiple`` says whether one tool may stack several extensions of that kind;
        ``config_schema`` is the declared settings schema, ``None`` for an extension that takes none.
        """
        ...
