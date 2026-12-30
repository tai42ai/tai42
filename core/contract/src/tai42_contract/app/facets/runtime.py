"""Process runtime/admin facets: clients, lifecycle, admin, config, backup, sub-app, monitoring."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from typing import Any, Protocol, runtime_checkable

from tai42_contract.backend.runtime import FleetOpApplied
from tai42_contract.backup import BackupSectionInfo, BackupSectionReport
from tai42_contract.clients import BaseClient
from tai42_contract.config import ConfigManager
from tai42_contract.monitoring import Monitoring
from tai42_contract.sub_mcp import SubMcpAppRouter


@runtime_checkable
class AppMonitoring(Protocol):
    """Registration and access for the process monitoring backend."""

    def register_monitoring(self, builder: Callable[..., Any] | None = None) -> Callable[..., Any]:
        """Register the monitoring backend builder, or return a decorator when ``builder`` is omitted."""
        ...

    @property
    def active(self) -> Monitoring:
        """The active monitoring backend (impl type behind the contract protocol)."""
        ...


@runtime_checkable
class AppClients(Protocol):
    """Pooled async clients for the process."""

    def client_ctx[ClientT](
        self,
        client_cls: type[BaseClient[ClientT]],
        settings: Any = None,
        *,
        fresh: bool = False,
        **kwargs: Any,
    ) -> AbstractAsyncContextManager[ClientT]:
        """Yield a connected client as an async context manager.

        Pooled per loop + connection params, or one-shot when ``fresh=True``.
        ``settings`` is a kit ``ClientSettings`` whose ``client_kwargs()`` supplies
        the connection key.
        """
        ...


@runtime_checkable
class AppLifecycle(Protocol):
    """Startup, shutdown, reload, and post-swap lifecycle hook registration."""

    def on_startup(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Register ``func`` to run at the process's start and again at every reload (usable as a decorator).

        Each start and each reload builds the app anew, and ``func`` runs once in each build, before
        that build serves: what it does must hold when done again. One that raises refuses the build.
        """
        ...

    def on_shutdown(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Register ``func`` to run at process shutdown (usable as a decorator)."""
        ...

    def on_reload(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Register ``func`` to run at every reload and never at the process's start (usable as a decorator).

        It runs in the reload's build, after the ``on_startup`` handlers, which run there too; one
        registered on both runs once. One that raises refuses the build.
        """
        ...

    def on_post_swap(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Register a handler run on the serving loop once its generation serves.

        Run at boot and after every epoch swap: an act it awaits acts for the generation that
        serves, and a background loop it spawns (a periodic poll or sweep) attaches to the
        serving loop and retires with its generation.
        """
        ...

    def register_periodic_loop(self, cancel: Callable[[], Awaitable[None]]) -> None:
        """Hand the serving generation a background loop an ``on_post_swap`` handler started.

        ``cancel`` ends the loop and returns once it has ended. It is awaited when a reload replaces
        the generation, before the next generation's ``on_post_swap`` handlers run.
        """
        ...

    def on_fleet_op_applied(self, func: Callable[[FleetOpApplied], Any]) -> Callable[[FleetOpApplied], Any]:
        """Register a handler fired after any worker-bus op applies in this process.

        Also fired after the reconnect self-resync reload. The handler takes ONE argument — the
        applied op with its declared effects (:class:`~tai42_contract.backend.FleetOpApplied`);
        decide on ``effects``, never on ``op`` (a query op declares none). Its ``budget`` is the
        seconds remaining before the publisher's report cut, measured from this process's
        receipt of the op; a post-apply obligation that cannot finish within it must raise.
        """
        ...

    async def wait_until_ready(self) -> None:
        """Block until this process's first boot self-resync has completed.

        That is the point at which the tool registry is fully built and stable for
        the run. A backend runtime that forks a child (or otherwise consumes queued work)
        per job awaits this before its work loop accepts anything: the boot
        self-resync rebuilds the tool registry non-atomically, so a worker that
        dequeued and forked mid-rebuild would run the job against a half-built
        registry. The latch is one-way — it resolves once and stays resolved, so
        a later bus reconnect (which re-runs the self-resync while the app is
        already live) never un-readies the process.
        """
        ...

    def waiting_on_fleet_work(self) -> AbstractAsyncContextManager[None]:
        """Span a wait of the current request, supervised tool run or admitted job on work outside this process.

        For work that may drive this process's reload, such as a queued job whose change the
        fleet applies. While the wait lasts, the reload's retire neither counts it against the
        drain budget nor closes its transport, so it never severs the waiting work; once the wait
        ends that work is drained like any other. Off a served request, supervised run or
        admitted job nothing is recorded. The span adds no bound: the wait keeps its own.
        """
        ...

    def admitted_job(self) -> AbstractContextManager[None]:
        """Admit the enclosed body, one backend job's run, as the live serving generation's work.

        The admission holds while the body runs on the serving loop. A config reload's retire then
        drains it: it waits, within the drain budget, for the job to end before it closes the
        generation's loop-bound resources (its transports, client pools, checkpoint savers and
        stores). While the job waits on a recorded lock (``waiting_on_fleet_work``, the reload
        gate) it is not counted, and a reload the job itself drives does not wait on it. A job on
        any other event loop is not the serving generation's work: nothing is recorded, and that
        loop's end releases its resources.
        """
        ...

    def exempt_current_request_from_drain(self) -> None:
        """Leave the current request out of its generation's retire drain from now on.

        For a request that streams until its reader leaves: called before the stream's first frame, a
        config reload neither waits its drain budget on the stream nor logs it as still in flight.
        The stream goes on across the reload until its reader leaves. Off a served request nothing
        happens.
        """
        ...


@runtime_checkable
class AppAdmin(Protocol):
    """In-process admin operations: MCP binding, tool reload, config reload."""

    async def reload_mcp(self, title: str) -> dict[str, Any]:
        """Rebind the MCP server titled ``title`` and return its status."""
        ...

    async def deregister_mcp(self, title: str) -> dict[str, Any]:
        """Remove the MCP server titled ``title`` and return its status."""
        ...

    async def reload_config(self) -> dict[str, Any]:
        """Re-init the process config in place and return the reload report."""
        ...

    def tool_reloader(self, kind: str) -> Callable[..., Any]:
        """Register an async ``(action, name) -> dict`` reloader for ``kind``."""
        ...

    async def run_tool_reload(self, kind: str, action: str, name: str) -> dict[str, Any]:
        """Run the registered ``kind`` reloader for ``action`` on ``name``."""
        ...

    async def reload_failed_mcps(self) -> list[dict[str, Any]]:
        """Retry every MCP that failed to bind and return their statuses."""
        ...

    async def bind_listed_mcps(self, titles: list[str]) -> list[dict[str, Any]]:
        """Bind each of ``titles`` from its kept listing, bound or failed before, and return their statuses."""
        ...

    async def list_entries_with_connection(
        self, titles: list[str], connection_id: str, principal: str | None
    ) -> list[str]:
        """List each managed entry of ``titles`` with connection ``connection_id`` as ``principal``; keep the answers.

        Returns the titles listed and kept. A failed listing fails that entry alone: it is logged, and
        recorded failed on this worker where no listing of it is kept. One that outlasts the call's wait
        goes on, and its answer is kept and bound when it arrives.
        """
        ...

    async def advertised_mcp_tools(self, title: str) -> list[dict[str, Any]]:
        """List every tool in the listing this worker bound MCP server ``title`` from, before the manifest's selection.

        Each row says why a selected tool is not bound (``unbound_reason``, from the binder's records).
        Answers from the listing held since the bind and never starts the server. Raises ``LookupError``
        for a title not in the live manifest, and
        :class:`~tai42_contract.manifest.errors.McpListingUnavailableError` when this worker holds no
        listing for the title.
        """
        ...

    def list_failed_mcps(self) -> list[dict[str, Any]]:
        """List the MCPs that failed to bind."""
        ...

    def live_mcp_status(self) -> dict[str, Any]:
        """Snapshot the in-process MCP-binding state."""
        ...

    @property
    def live_manifest(self) -> dict[str, Any]:
        """The manifest currently live in this process."""
        ...


@runtime_checkable
class AppConfig(Protocol):
    """Access to the process config manager."""

    @property
    def config_manager(self) -> ConfigManager:
        """The process config manager."""
        ...


@runtime_checkable
class AppBackup(Protocol):
    """Registry for named backup sections and the run of one section's export/import.

    A plugin (or the host itself, the first consumer) registers a section under
    ``name`` by supplying an ``exporter()`` that returns a JSON-safe payload and
    an ``importer(payload)`` that applies it and returns a :class:`BackupSectionReport`.
    ``sections()`` lists the registered sections for the UI. ``export_section``
    / ``import_section`` run one section's exporter/importer by name and raise
    loudly on an unknown name — never a silent no-op. ``import_section`` also
    validates the importer's result against :class:`BackupSectionReport` and raises
    naming the section on a wrong shape, so the platform never reads keys out of an
    opaque object.
    """

    def register_section(
        self, name: str, exporter: Callable[[], Any], importer: Callable[[Any], Any], *, secret: bool = False
    ) -> None:
        """Register a backup section's exporter/importer under ``name``."""
        ...

    def sections(self) -> list[BackupSectionInfo]:
        """List the registered backup sections."""
        ...

    async def export_section(self, name: str) -> Any:
        """Run one section's exporter by ``name`` and return its payload, awaiting an async exporter."""
        ...

    async def import_section(self, name: str, payload: Any) -> BackupSectionReport:
        """Apply ``payload`` via one section's importer by ``name``, returning the validated report.

        Awaits an async importer, validates its result against
        :class:`BackupSectionReport`, and raises naming the section on a wrong shape.
        """
        ...


@runtime_checkable
class AppSubApp(Protocol):
    """Access to the sub-app MCP router."""

    @property
    def mcp_sub_app_router(self) -> SubMcpAppRouter:
        """The router for mounted sub-app MCP servers."""
        ...
