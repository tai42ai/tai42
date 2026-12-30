"""Probe the MCP servers of a generation and track the failed set + live MCP status."""

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

import httpx
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError, ConnectorError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.errors import ClientConnectError
from tai42_contract.manifest import TaiMCPConfig
from tai42_contract.manifest.errors import McpListingUnavailableCause, McpListingUnavailableError
from tai42_kit.sandbox.settings import sandbox_settings
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app import lifecycle as _lifecycle
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.managed_listing import (
    ActListingFailedError,
    ManagedEntryNeedsConnectionError,
    act_listing_failure,
    connection_change,
    connection_to_list_with,
    list_entry,
    list_with_connection,
    listed_state,
    served_prefix,
)
from tai42_skeleton.connectors.runtime.http_status import CREDENTIAL_REFUSED_STATUSES, exception_chain, mcp_http_status
from tai42_skeleton.connectors.store.listing_store import KeptListing, listing_store_configured, read_kept_listing
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.settings.cache import mcp_reload_probe_timeout
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.mcp_start import McpStartPending, StartClient, StartId, outcome_text, start_listing
from tai42_skeleton.tools.naming import is_served_under, name_length_refusal, normalized_name

if TYPE_CHECKING:
    import mcp

    from tai42_skeleton.app.serving_core import ServingCore

logger = logging.getLogger(__name__)

# Exception types (matched anywhere in the cause chain) that mark a probe failure as
# the server being UNREACHABLE — a transport/connect error or a timeout — rather than a
# reachable server answering with an error. ``httpx.TransportError`` covers connect,
# read, write and pool timeouts; ``asyncio.TimeoutError`` is a start outrunning the
# start budget.
_UNREACHABLE_EXC: tuple[type[BaseException], ...] = (
    asyncio.TimeoutError,
    ConnectionError,
    httpx.TransportError,
    ClientConnectError,
)


def _mcp_failure_category(exc: BaseException, http_status: int | None) -> str:
    """A coarse, credential-free category for a failed server.

    One of ``auth`` / ``unreachable`` / ``starting`` / ``error``.

    ``auth`` for a 401/403, a server listed with a connection alone or a connection refused to a
    connection's listing (a credential problem, not an outage); ``unreachable`` for a
    transport/connect error or a start that outran the start budget, with no HTTP status;
    ``starting`` for a start still in progress when its caller stopped waiting; ``error`` for
    any other HTTP status the server answered with, or an otherwise-unclassified failure.
    """
    if isinstance(exc, McpStartPending):
        return "starting"
    if http_status in CREDENTIAL_REFUSED_STATUSES:
        return "auth"
    needs_a_connection = (ManagedEntryNeedsConnectionError, ConnectionRefusedByResolverError, ConnectorError)
    if any(isinstance(err, needs_a_connection) for err in exception_chain(exc)):
        return "auth"
    if http_status is not None:
        return "error"
    if any(isinstance(err, _UNREACHABLE_EXC) for err in exception_chain(exc)):
        return "unreachable"
    return "error"


def _failure_message(exc: BaseException) -> str:
    """The failure's text; an exception group's carries its members' texts after its own message."""
    if isinstance(exc, BaseExceptionGroup):
        return f"{exc.message}: " + "; ".join(_failure_message(member) for member in exc.exceptions)
    return error_text(exc)


def _unbound_reason(core: "ServingCore", title: str, name: str) -> str:
    """Why the selected, listed tool ``name`` of server ``title`` is not bound in the serving generation ``core``.

    ``unusable_schema`` when the bind skipped it because its input schema cannot be adapted,
    ``name_too_long`` when it skipped it for its name's length, and ``pending_bind`` for any other
    cause: a bind of the title is in progress, the row was re-read into the live manifest after the
    title's bind and binds it at the title's next reload, or its name is taken.
    """
    # Imported here: the binding package imports this lifecycle package.
    from tai42_skeleton.tools.binding.registration import UNUSABLE_SCHEMA

    skipped = core._mcp_skipped_tools.get(title, {}).get(name)
    if skipped == UNUSABLE_SCHEMA:
        return UNUSABLE_SCHEMA
    return "name_too_long" if skipped is not None and skipped == name_length_refusal(name) else "pending_bind"


def _listing_unavailable(title: str, record: dict[str, Any] | None) -> McpListingUnavailableError:
    """The error of a listing read of ``title`` with no listing held, from its failed ``record`` or ``None``."""
    if record is None:
        return McpListingUnavailableError(
            title, "not_loaded", f"MCP server {title!r} is not loaded on this worker; a reload binds it"
        )
    cause: McpListingUnavailableCause = "starting" if record["category"] == "starting" else "failed"
    return McpListingUnavailableError(title, cause, record["message"])


class McpProbeMixin(LifecycleState):
    """Lifecycle mixin that probes the generation's MCP servers and tracks their binding health."""

    def _server_configs(self) -> dict[str, TaiMCPConfig]:
        """The MCP servers this generation binds, by title, in the order they bind.

        The manifest's entries, then the connectors' mounted servers by connector id.
        """
        manifest = self._manifest
        configs = dict(manifest.mcp_map) if manifest is not None else {}
        for server in sorted(self._mounted_servers.values(), key=lambda server: server.ref.connector_id):
            configs[server.title] = server.config
        return configs

    def _open_listing_client(self, effective: TaiMCPConfig) -> AbstractAsyncContextManager[Any]:
        """A one-shot, off-pool MCP client of ``effective`` for one listing."""
        return self.clients.client_ctx(StartClient, fresh=True, config=effective.model_dump())

    async def _probe_mcp(
        self, config: TaiMCPConfig, *, wait: float | None = None, ask_server: bool = False
    ) -> list["mcp.types.Tool"]:
        """List one MCP server's tools, waiting ``wait`` for the start.

        The start runs as a task of the serving loop (:func:`start_listing`), bounded by the start
        budget in force for the server; ``wait`` bounds only this caller and defaults to the
        whole start budget. A start that ends within the wait returns its tools or raises its
        error, and callers decide whether to skip-and-record or surface it. A start still in
        progress when the wait ends raises :class:`McpStartPending`; the caller stopping its
        wait does not tear the start down — only the start budget does — and its outcome is
        applied on the serving loop when it arrives (:meth:`_apply_late_probe`). With no
        serving loop bound, :func:`start_listing` waits the start out whatever the wait, so
        the probe never answers with a pending start there. The listing sends no credential
        (:func:`list_entry`): a managed entry answers from its kept listing with no request
        unless ``ask_server`` (the reload doors), and is asked with no credential where none is
        kept; a mounted server the generation holds with its kept listing answers that one. Each
        request is a one-shot, off-pool :class:`StartClient` so no raw fastmcp
        ``Client`` is opened by the app.

        One start of a server runs at a time in a serving generation: a probe of the same
        ``config`` while a start of it launched in this generation is in flight joins that start
        (its key is the generation and the config), whichever door launched it, and gets its
        outcome, or the pending that names it; a start in flight lists with no credential, as the
        joining door would where it asks the server. A new serving generation
        launches its own start, and an older generation's start is never applied to its records
        (:meth:`_apply_probe_outcome`).
        """
        # Resolved now: a start may end after the serving generation was replaced.
        core = self._serving_core
        server = core._mounted_servers.get(config.title)
        if server is not None and server.kept_tools is not None and not ask_server:
            return server.kept_tools
        prefix = served_prefix(core._mounted_servers, config.title)

        return await start_listing(
            lambda: list_entry(config, self._open_listing_client, _list_tools, prefix=prefix, ask_server=ask_server),
            title=config.title,
            key=(core, config.model_dump_json()),
            wait=wait,
            lifetime=entry_settings(config).probe_timeout_seconds,
            on_late_outcome=self._apply_late_probe(config),
        )

    async def _list_entries_with_connection(
        self, titles: list[str], connection_id: str, principal: str | None
    ) -> list[str]:
        """Inside a connection's act: list each server of ``titles`` with the connection; keep the answers.

        The servers are the live generation's, listed concurrently (:meth:`_list_in_act`), the act
        waiting each one's start budget. Returns the titles listed and kept. A failed listing
        fails that server alone and is logged at ERROR; where no listing of it is kept it is recorded
        failed on this worker, as a reload body (its category ``auth`` where the credential or the
        connection was refused, ``starting`` where its start goes on past the act's wait). A title of
        no server is logged and not listed.
        """
        async with reload_gate.synchronized():
            core = self._serving_core
            known = self._server_configs()
        configs = [known[title] for title in titles if title in known]
        listed: list[str] = []
        failures: list[tuple[TaiMCPConfig, ActListingFailedError | McpStartPending]] = []
        for title in titles:
            if title not in known:
                logger.error("connection %s: no MCP server is titled %r; not listed", connection_id, title)

        outcomes = await asyncio.gather(
            *(self._list_in_act(core, config, connection_id, principal) for config in configs), return_exceptions=True
        )
        for config, outcome in zip(configs, outcomes, strict=True):
            if outcome is None:
                listed.append(config.title)
            elif isinstance(outcome, (ActListingFailedError, McpStartPending)):
                failures.append((config, outcome))
            else:
                raise outcome
        await self._settle_act_listing_failures(failures)
        return listed

    async def _list_in_act(
        self, core: "ServingCore", config: TaiMCPConfig, connection_id: str, principal: str | None
    ) -> None:
        """List the server of ``config`` with the connection and keep the answer, waiting its start budget for it.

        The connection is handed out in the act, as ``principal``; the listing itself is a start
        (:func:`start_listing`) that holds nothing of the act but that connection. One runs at a time per
        server and connection: its key is the generation ``core``, the config, the connection and what a
        listing is made with of it (:func:`listed_state`), so an act after a reconnect, a sub-services
        change or an edit of the server lists anew. A start that outlasts the wait raises
        :class:`McpStartPending` and goes on for as long as a sandbox may take to be created and the
        server then to start; its outcome is applied by :meth:`_apply_late_act_listing`.
        """
        wait = entry_settings(config).probe_timeout_seconds
        ends = asyncio.get_running_loop().time() + wait
        try:
            async with asyncio.timeout_at(ends):
                connection = await connection_to_list_with(config, connection_id, principal)
        except TimeoutError as exc:
            raise act_listing_failure(config.title, connection_id, f"no answer within {wait}s") from exc
        prefix = served_prefix(core._mounted_servers, config.title)
        try:
            await start_listing(
                lambda: list_with_connection(
                    config,
                    connection,
                    self._open_listing_client,
                    _list_tools,
                    prefix=prefix,
                    outdated=lambda: self._act_listing_outdated(config, connection),
                ),
                title=config.title,
                key=(core, config.model_dump_json(), connection.id, listed_state(connection)),
                wait=max(ends - asyncio.get_running_loop().time(), 0),
                lifetime=sandbox_settings().create_timeout_seconds + wait,
                on_late_outcome=self._on_serving_loop(
                    config.title,
                    lambda start, outcome: self._apply_late_act_listing(config, connection, start, outcome),
                ),
            )
        except McpStartPending as pending:
            # The act waited for the connection too: the text names its whole wait.
            raise McpStartPending(config.title, wait, pending.lifetime, start=pending.start) from None
        except ActListingFailedError:
            raise
        except Exception as exc:
            raise act_listing_failure(config.title, connection_id, error_text(exc)) from exc

    async def _act_listing_outdated(self, config: TaiMCPConfig, connection: ResolvedConnection) -> str | None:
        """Why a listing of ``config`` made with ``connection`` stands no more, or ``None`` where it does."""
        if self._server_configs().get(config.title) != config:
            return "the server was changed or removed meanwhile"
        return await connection_change(connection)

    async def _apply_late_act_listing(
        self, config: TaiMCPConfig, connection: ResolvedConnection, start: StartId, outcome: Any
    ) -> None:
        """On the serving loop: apply the outcome of the act's listing ``start``, whose act stopped waiting.

        A kept answer binds the server on every worker, as an act's does. A failure is recorded where
        the server's failed record waits on ``start``; where it waits on none it is settled as an act's
        (:meth:`_settle_act_listing_failures`), unless the listing is outdated. Any other is logged.
        """
        if not isinstance(outcome, BaseException):
            # Imported here: the connection service imports this lifecycle package.
            from tai42_skeleton.connectors.service.connection_service.listing import bind_on_every_worker

            await bind_on_every_worker([config.title])
            return
        failure = outcome
        if not isinstance(failure, ActListingFailedError):
            failure = act_listing_failure(config.title, connection.id, error_text(outcome))
            failure.__cause__ = outcome

        async def _recorded() -> bool:
            if self._start_awaited_by(config.title) is not start:
                return False
            self._record_failed_mcp(config, failure)
            return True

        if await reload_gate.run(_recorded, reimports=False):
            return
        outdated = await self._act_listing_outdated(config, connection)
        if outdated is None and self._start_awaited_by(config.title) is None:
            await self._settle_act_listing_failures([(config, failure)])
        else:
            logger.info("%s; a later change of the server or the connection stands", failure)

    async def _settle_act_listing_failures(
        self, failures: list[tuple[TaiMCPConfig, ActListingFailedError | McpStartPending]]
    ) -> None:
        """Log each act listing that gave no answer; record, as one reload body, each server with no kept listing.

        A failure logs at ERROR, a start that goes on at INFO. A start that ended meanwhile is not
        recorded: its late outcome is.
        """
        unkept: list[tuple[TaiMCPConfig, ActListingFailedError | McpStartPending]] = []
        for config, failure in failures:
            kept = await self._kept_listing_or_none(config.title)
            if kept is None:
                unkept.append((config, failure))
            else:
                level = logging.INFO if isinstance(failure, McpStartPending) else logging.ERROR
                logger.log(level, "%s; its listing kept at %s stays bound", failure, kept.listed_at.isoformat())
        if not unkept:
            return

        async def _record() -> None:
            for config, failure in unkept:
                if isinstance(failure, McpStartPending) and failure.start.ended:
                    continue
                self._record_failed_mcp(config, failure)

        await reload_gate.run(_record, reimports=False)

    @staticmethod
    async def _kept_listing_or_none(title: str) -> KeptListing | None:
        """The kept listing of ``title``; a read that fails is logged at ERROR and counts as none kept."""
        if not listing_store_configured():
            return None
        try:
            return await read_kept_listing(title)
        except Exception:
            logger.error("managed entry %r: its kept listing could not be read", title, exc_info=True)
            return None

    def _apply_late_probe(self, config: TaiMCPConfig) -> Callable[[StartId, Any], None]:
        """The hook that applies the outcome of a start ``_probe_mcp`` stopped waiting for.

        On the serving loop, as a reload body, :meth:`_apply_late_outcome`
        applies it only when the title's ``starting`` record waits on that very start.
        """
        return self._on_serving_loop(
            config.title, lambda start, outcome: self._apply_late_outcome(config, start, outcome)
        )

    def _on_serving_loop(
        self, title: str, apply: Callable[[StartId, Any], Coroutine[Any, Any, None]]
    ) -> Callable[[StartId, Any], None]:
        """The late-outcome hook of a start of ``title`` that runs ``apply`` on the serving loop.

        Called on the start's loop when the start ends. A start that ends once no serving loop is bound or
        running (``app_context`` has unbound it) leaves nothing to apply on: logged at ERROR.
        """

        def hook(start: StartId, outcome: Any) -> None:
            loop = self.serving_loop()
            if loop is None or not loop.is_running():
                logger.error(
                    "MCP server '%s' finished starting after its caller stopped waiting, but no serving loop "
                    "is running to apply the outcome (%s)",
                    title,
                    outcome_text(outcome),
                )
                return
            future = asyncio.run_coroutine_threadsafe(apply(start, outcome), loop)
            future.add_done_callback(lambda done: _log_late_apply_failure(title, done))

        return hook

    async def _apply_late_outcome(self, config: TaiMCPConfig, start: StartId, outcome: Any) -> None:
        """On the serving loop, as a reload body (``reload_gate.run``): apply the late outcome of ``start``.

        It applies, through :meth:`_apply_probe_outcome`, only when the title's failed
        record waits on ``start``; otherwise it is logged with the reason and dropped.
        """
        result = await reload_gate.run(
            lambda: self._apply_probe_outcome(config.title, config, outcome, awaited=start), reimports=False
        )
        if result is not None:
            logger.info("MCP server '%s' late start applied: %s", config.title, result["status"])

    def _listed_mcp_tools(self, config: TaiMCPConfig) -> list[tuple[str, "mcp.types.Tool"]]:
        """Every tool in the listing this worker bound the server of ``config`` from, paired with its served name.

        Reads the live serving generation's retained listing and never starts the server. With
        no listing held for the title, raises :class:`McpListingUnavailableError` whose cause is
        read from the title's failed record: ``starting`` for a ``starting`` record, ``failed`` for
        any other record (its recorded message), ``not_loaded`` when the generation holds none.
        """
        core = self._live_serving_core
        listing = core._mcp_listed_tools.get(config.title)
        if listing is None:
            raise _listing_unavailable(config.title, core._failed_mcps.get(config.title))
        prefix = served_prefix(core._mounted_servers, config.title)
        return [(normalized_name(prefix, tool.name), tool) for tool in listing]

    async def _served_mcp_names(self, config: TaiMCPConfig) -> list[str]:
        """The served names of the bindable tools in the listing this worker bound ``config``'s server from.

        A tool whose served name is too long or whose input schema the binder cannot adapt is left out. Raises
        :class:`McpListingUnavailableError` when this worker holds no listing for the title.
        """
        # Imported here: the binding package imports this lifecycle package.
        from tai42_skeleton.tools.binding.registration import adapt_mcp_tool

        pairs = self._listed_mcp_tools(config)
        # Resolved once, outside the per-tool guard, so a malformed depth setting raises.
        schema_max_depth = entry_settings(config).schema_max_depth
        served: list[str] = []
        for name, tool in pairs:
            if name_length_refusal(name) is not None:
                continue
            try:
                adapt_mcp_tool(config, tool, name, schema_max_depth)
            except Exception:
                # The binder's own unusable-schema skip: the tool binds on no worker.
                logger.info("mcp %r tool %r is not served: unusable input schema", config.title, name, exc_info=True)
                continue
            served.append(name)
        return served

    async def _advertised_mcp_tools(self, title: str) -> list[dict[str, Any]]:
        """Every tool in the listing this worker bound MCP server ``title`` from, with its bind state.

        Rows cover the whole listing, before the selection, and ``selected`` is the live row's, or the
        mounted server's, selection. Reads the live serving generation and never starts the server, and is not
        reload-gated: a read during a bind of the title answers that bind's records as they stand.
        ``unbound_reason`` is set only for a selected row that is not bound (:func:`_unbound_reason`).
        Raises ``LookupError`` for a title of no server of the live generation and
        :class:`McpListingUnavailableError` when this worker holds no listing for the title.
        """
        core = self._live_serving_core
        server = core._mounted_servers.get(title)
        config = server.config if server is not None else _manifest_entry(core, title)
        if config is None:
            raise LookupError(f"unknown mcp title {title!r}")
        pairs = self._listed_mcp_tools(config)
        # Snapshot-copied: this read may run on a backend job's thread while a bind on the
        # serving loop adds to the set.
        bound_names = set(core._mcp_bound_tools.get(title, ()))
        rows: list[dict[str, Any]] = []
        for name, tool in pairs:
            selected = selection_admits(name, config.include, config.exclude)
            bound = name in bound_names
            rows.append(
                {
                    "name": name,
                    "title": tool.title,
                    "description": tool.description,
                    "selected": selected,
                    "bound": bound,
                    "unbound_reason": _unbound_reason(core, title, name) if selected and not bound else None,
                }
            )
        return sorted(rows, key=lambda row: row["name"])

    def _start_awaited_by(self, title: str) -> StartId | None:
        """The start the failed record of ``title`` waits on: set for a ``starting`` record, else ``None``."""
        record = self._failed_mcps.get(title)
        return record.get("start") if record is not None else None

    async def _load_mcps(
        self,
    ) -> tuple[list[tuple[TaiMCPConfig, Any]], list[tuple[TaiMCPConfig, BaseException]]]:
        """List every MCP server of the generation concurrently, each isolated.

        Returns ``(successes, failures)`` and never raises for one server, so a
        dead/slow MCP can't abort startup.
        """
        configs = self._server_configs()
        if not configs:
            return [], []

        # A RELOAD holds the reload gate while the fleet is live, so a slow or unreachable
        # server must not hold the rebuild for the whole start budget — it would stall every
        # reload-gated write and fleet-reload convergence. A rebuild waits only the short reload
        # budget; a start still in progress then is recorded ``starting`` and goes on, as a task
        # of the serving loop, up to the start budget, binding through the late-outcome apply when
        # it completes; with no serving loop bound, the start is waited out instead
        # (:func:`start_listing`). The one-time cold boot waits each server's whole start budget.
        wait = mcp_reload_probe_timeout() if _lifecycle.is_epoch_rebuild_in_progress() else None

        async def run_one(config: TaiMCPConfig):
            try:
                tools = await self._probe_mcp(config, wait=wait)
            except Exception as e:
                return config, None, e
            else:
                return config, tools, None

        results = await asyncio.gather(*(run_one(cfg) for cfg in configs.values()))
        successes, failures = [], []
        for config, tools, error in results:
            if error is None:
                successes.append((config, tools))
            else:
                failures.append((config, error))
        return successes, failures

    def _record_failed_mcp(self, server: TaiMCPConfig, exc: BaseException) -> None:
        """Record the failed MCP ``server`` as ``unavailable`` with a credential-free failure detail, and log it.

        The shared seam of every failed-probe door (boot ``_load_mcps``, the reprobe
        loop, and the ``reload_mcp`` / ``reload_failed_mcps`` doors), so what a failure
        records is decided in one place. Stores the coarse ``unavailable`` status, a
        credential-free ``category`` (``auth`` / ``unreachable`` / ``starting`` / ``error``),
        the redacted exception ``message``, a group's with its
        members' texts (``mcp_health.redact_probe_error`` strips URL-embedded credentials, the same way the
        dispatch-health record does) and the ``http_status`` the exception carries when it
        has one. Of ``server`` its title alone is stored — ``list_failed_mcps`` is LLM-callable and
        the config carries credentials — and the exception CLASS goes only to the operator
        log, not the LLM-callable record. So a 401 reads as ``auth``, never as an outage. A
        failure logs at ERROR. A ``starting`` record logs at INFO and its message adds that
        the server binds once its start lists its tools: every door that records one launches its
        start with a hook that applies the late outcome.
        A ``starting`` record keeps the start the pending names, the one it waits on, under
        ``start``; the listing leaves ``start`` out.
        """
        http_status = mcp_http_status(exc)
        category = _mcp_failure_category(exc, http_status)
        message = mcp_health.redact_probe_error(_failure_message(exc))
        if isinstance(exc, McpStartPending):
            message = f"{message}; it binds once its start lists its tools"
        record: dict[str, Any] = {
            "status": "unavailable",
            "category": category,
            "message": message,
            "http_status": http_status,
        }
        if isinstance(exc, McpStartPending):
            record["start"] = exc.start
        self._failed_mcps[server.title] = record
        if category == "starting":
            # Not a failure: the start goes on, and its outcome is applied to this record.
            logger.info(
                "MCP server '%s' still starting, recorded starting until its start completes: %s",
                server.title,
                message,
            )
            return
        logger.error(
            "MCP server '%s' unavailable — skipped, recorded for reload (category=%s class=%s http_status=%s): %s",
            server.title,
            category,
            type(exc).__name__,
            http_status,
            message,
        )

    def _missing_tools_ignore(self) -> frozenset[str]:
        """Return the tool names an MCP server was to provide that are legitimately absent.

        Two kinds, so ``tools.validation`` must not raise for them: the names the failed
        MCP servers were to provide (the servers are down), which are their include names and the
        extended tools under their served prefix that their selection admits and no ``tools`` entry
        includes; and the names a bound server did not bind — an include name its listing did not
        carry (the advertised-tools read reports it as ``unadvertised``) and a name the binder
        skipped (logged at the bind and recorded with its reason) — unless a ``tools`` entry
        includes the same name. The failed-server names match by the name alone, so validation is
        slightly under-strict for another server's missing tool whose name also carries a failed
        server's prefix — collisions are unlikely and not crashing wins.
        """
        ignore: set[str] = set()
        title_map = getattr(self._manifest, "include_title_mcp_tools_map", {}) or {}
        exclude_map = getattr(self._manifest, "exclude_title_mcp_tools_map", {}) or {}
        module_map = getattr(self._manifest, "include_module_tools_map", {}) or {}
        module_includes: set[str] = set().union(*module_map.values())
        extended = set(getattr(self._manifest, "tool_extensions", {}) or {}) - module_includes
        for title in self._failed_mcps:
            prefix = served_prefix(self._mounted_servers, title)
            include = title_map.get(title, frozenset())
            exclude = exclude_map.get(title, frozenset())
            ignore |= set(include)
            ignore |= {
                name for name in extended if is_served_under(prefix, name) and selection_admits(name, include, exclude)
            }
        for title, bound in self._mcp_bound_tools.items():
            wanted = set(title_map.get(title, set())) | self._mcp_skipped_tools.get(title, {}).keys()
            ignore |= wanted - bound - module_includes
        return frozenset(ignore)

    def _list_failed_mcps(self) -> list[dict[str, Any]]:
        """List MCP servers skipped due to a failed viability check, each with its failure detail.

        Every row carries ``title`` + the recorded record (``status``, credential-free
        ``category``, redacted ``message``, ``http_status``) — see
        :meth:`_record_failed_mcp`; the start a ``starting`` record waits on is not listed.
        No config, no unredacted text — this is LLM-callable, logged and broadcast, and the
        config carries credentials. Per-process: in a
        multi-worker backend this reflects only the current process.

        Reads race a reload a backend job drives on its own thread, mutating ``_failed_mcps`` (this read is
        deliberately not reload-gated, so status keeps answering mid-reload), so
        the dict is snapshot-copied — a single C-level op, atomic under the GIL —
        before iterating.
        """
        return [
            {"title": title, **{key: value for key, value in record.items() if key != "start"}}
            for title, record in dict(self._failed_mcps).items()
        ]

    def _live_mcp_status(self) -> dict[str, Any]:
        """Snapshot the in-process MCP-binding state.

        Returns ``{"bound": {title: [tool, ...]}, "failed": [{title, status}],
        "health": {title: {last_success, last_error, consecutive_failures,
        failing_since}}, "skipped": {title: [{name, reason}, ...]}}`` (consumed by
        ``GET /api/mcp-status``). ``skipped`` holds the titles whose bind skipped a tool, each with
        :func:`skipped_rows`. ``health`` covers
        every bound and failed title; a never-called MCP carries the block at its
        empty values. The four fields are this worker's passive dispatch health —
        per-process, so a fleet report reads each worker's own.

        Reads race a reload a backend job drives on its own thread, mutating ``_mcp_bound_tools`` and
        ``_mcp_skipped_tools`` (this read is deliberately not reload-gated, so status keeps answering
        mid-reload), so each dict and each per-title collection are snapshot-copied
        — single C-level ops, atomic under the GIL — before iterating.
        """
        bound = {title: sorted(set(tools)) for title, tools in dict(self._mcp_bound_tools).items()}
        failed = self._list_failed_mcps()
        titles = set(bound) | {row["title"] for row in failed}
        return {
            "bound": bound,
            "failed": failed,
            "health": {title: mcp_health.snapshot(title) for title in sorted(titles)},
            "skipped": {title: skipped_rows(skips) for title, skips in dict(self._mcp_skipped_tools).items() if skips},
        }


def _manifest_entry(core: "ServingCore", title: str) -> TaiMCPConfig | None:
    """The ``mcp`` entry ``title`` of the manifest the generation ``core`` serves."""
    manifest = core._manifest
    return next((cfg for cfg in manifest.mcp if cfg.title == title), None) if manifest is not None else None


def skipped_rows(skips: dict[str, str]) -> list[dict[str, str]]:
    """The ``{name, reason}`` of each tool a bind skipped (``skips``: the served name -> why), by name."""
    return [{"name": name, "reason": reason} for name, reason in sorted(dict(skips).items())]


def _log_late_apply_failure(title: str, done: concurrent.futures.Future[None]) -> None:
    """Surface a late apply that did not complete: a failure at ERROR with its trace."""
    if done.cancelled():
        logger.info("MCP server '%s': applying its late start outcome was cancelled (the serving loop stopped)", title)
        return
    error = done.exception()
    if error is not None:
        logger.error("MCP server '%s': applying its late start outcome failed", title, exc_info=error)


async def _list_tools(client: Any) -> list["mcp.types.Tool"]:
    return await client.list_tools()
