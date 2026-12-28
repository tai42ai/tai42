"""Probe manifest MCP servers and track the failed set + live MCP status."""

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

import httpx
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError, ConnectorError
from tai42_contract.errors import ClientConnectError
from tai42_contract.manifest import TaiMCPConfig
from tai42_contract.manifest.errors import McpListingUnavailableCause, McpListingUnavailableError

from tai42_skeleton.app import lifecycle as _lifecycle
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors.managed_listing import ActListingFailedError, list_entry, list_with_connection
from tai42_skeleton.connectors.runtime.http_status import exception_chain, mcp_http_status
from tai42_skeleton.connectors.store.listing_store import KeptListing, listing_store_configured, read_kept_listing
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.presets.errors import PresetStoreReadError
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.settings.cache import mcp_probe_timeout, mcp_reload_probe_timeout
from tai42_skeleton.settings.mcp_settings import mcp_dispatch_settings
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.mcp_start import McpStartPending, StartId, outcome_text, start_listing
from tai42_skeleton.tools.naming import normalized_name

if TYPE_CHECKING:
    import mcp

    from tai42_skeleton.app.serving_core import ServingCore

logger = logging.getLogger(__name__)

# The HTTP statuses that mark a probe failure as a CREDENTIAL problem, not an outage.
_AUTH_STATUSES = frozenset({401, 403})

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

    One of ``preset_store`` / ``auth`` / ``unreachable`` / ``starting`` / ``error``.

    ``preset_store`` when the preset store could not be read while the server's tools were
    being bound; ``auth`` for a 401/403 or a connection refused to a connection's listing (a
    credential problem, not an outage); ``unreachable`` for a
    transport/connect error or a start that outran the start budget, with no HTTP status;
    ``starting`` for a start still in progress when its caller stopped waiting; ``error`` for
    any other HTTP status the server answered with, or an otherwise-unclassified failure.
    """
    if any(isinstance(err, PresetStoreReadError) for err in exception_chain(exc)):
        return "preset_store"
    if isinstance(exc, McpStartPending):
        return "starting"
    if http_status in _AUTH_STATUSES:
        return "auth"
    if any(isinstance(err, (ConnectionRefusedByResolverError, ConnectorError)) for err in exception_chain(exc)):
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

    ``preset_conflict`` when the bind refused it because a stored preset owns its name,
    ``unusable_schema`` when the bind skipped it because its input schema cannot be adapted, and
    ``pending_bind`` when no bind of the title has applied the live row's selection to it yet: a
    bind of the title is in progress, or the row was re-read into the live manifest after the
    title's bind and binds it at the title's next reload.
    """
    if name in core._mcp_preset_conflicts.get(title, ()):
        return "preset_conflict"
    if name in core._mcp_unusable_tools.get(title, ()):
        return "unusable_schema"
    return "pending_bind"


def _listing_unavailable(title: str, record: dict[str, Any] | None) -> McpListingUnavailableError:
    """The error of a listing read of ``title`` with no listing held, from its failed ``record`` or ``None``."""
    if record is None:
        return McpListingUnavailableError(
            title, "not_loaded", f"MCP server {title!r} is not loaded on this worker; a reload binds it"
        )
    cause: McpListingUnavailableCause = "starting" if record["category"] == "starting" else "failed"
    return McpListingUnavailableError(title, cause, record["message"])


class McpProbeMixin(LifecycleState):
    """Lifecycle mixin that probes manifest MCP servers and tracks their binding health."""

    def _open_listing_client(self, effective: TaiMCPConfig) -> AbstractAsyncContextManager[Any]:
        """A one-shot, off-pool MCP client of ``effective`` for one listing."""
        return self.clients.client_ctx(_lifecycle.FastMCPClient, fresh=True, config=effective.model_dump())

    async def _probe_mcp(
        self, config: TaiMCPConfig, *, wait: float | None = None, ask_server: bool = False
    ) -> list["mcp.types.Tool"]:
        """List one MCP server's tools, waiting ``wait`` for the start.

        The start runs as a task of the serving loop (:func:`start_listing`), bounded by the start
        budget ``mcp_probe_timeout``; ``wait`` bounds only this caller and defaults to the
        whole start budget. A start that ends within the wait returns its tools or raises its
        error, and callers decide whether to skip-and-record or surface it. A start still in
        progress when the wait ends raises :class:`McpStartPending`; the caller stopping its
        wait does not tear the start down — only the start budget does — and its outcome is
        applied on the serving loop when it arrives (:meth:`_apply_late_probe`). With no
        serving loop bound, :func:`start_listing` waits the start out whatever the wait, so
        the probe never answers with a pending start there. The listing sends no credential
        (:func:`list_entry`): a managed entry answers from its kept listing with no request
        unless ``ask_server`` (the reload doors), and is asked with no credential where none is
        kept. Each request is a one-shot, off-pool ``FastMCPClient`` so no raw fastmcp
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

        return await start_listing(
            lambda: list_entry(config, self._open_listing_client, _list_tools, ask_server=ask_server),
            title=config.title,
            key=(core, config.model_dump_json()),
            wait=wait,
            lifetime=mcp_probe_timeout(),
            on_late_outcome=self._apply_late_probe(config),
        )

    async def _list_entries_with_connection(
        self, titles: list[str], connection_id: str, principal: str | None
    ) -> list[str]:
        """Inside a connection's act: list each managed entry of ``titles`` with the connection; keep the answers.

        The entries are read from the live manifest and listed concurrently in the act's own context,
        each bounded by the start budget, sending the connection as ``principal`` resolves it
        (:func:`list_with_connection`). Returns the titles listed and kept. A failed listing fails
        that entry alone and is logged at ERROR; where no listing of it is kept it is recorded failed
        on this worker, as a reload body (its category ``auth`` where the credential or the
        connection was refused). A title not in the manifest is logged and not listed.
        """
        async with reload_gate.synchronized():
            manifest = self._manifest
            mcp_map = dict((manifest.mcp_map if manifest else {}) or {})
        configs = [mcp_map[title] for title in titles if title in mcp_map]
        for title in titles:
            if title not in mcp_map:
                logger.error("connection %s: managed entry %r is not in the manifest; not listed", connection_id, title)

        async def _one(config: TaiMCPConfig) -> None:
            budget = mcp_probe_timeout()
            try:
                async with asyncio.timeout(budget):
                    await list_with_connection(config, connection_id, principal, self._open_listing_client, _list_tools)
            except TimeoutError as exc:
                raise ActListingFailedError(
                    f"{config.title}: the listing with connection {connection_id} failed: no answer within {budget}s"
                ) from exc

        outcomes = await asyncio.gather(*(_one(config) for config in configs), return_exceptions=True)
        listed: list[str] = []
        failures: list[tuple[TaiMCPConfig, ActListingFailedError]] = []
        for config, outcome in zip(configs, outcomes, strict=True):
            if outcome is None:
                listed.append(config.title)
            elif isinstance(outcome, ActListingFailedError):
                failures.append((config, outcome))
            else:
                raise outcome
        await self._settle_act_listing_failures(failures)
        return listed

    async def _settle_act_listing_failures(self, failures: list[tuple[TaiMCPConfig, ActListingFailedError]]) -> None:
        """Log each failed act listing at ERROR; record failed, as one reload body, each entry with no kept listing."""
        unkept: list[tuple[TaiMCPConfig, ActListingFailedError]] = []
        for config, failure in failures:
            kept = await self._kept_listing_or_none(config.title)
            if kept is None:
                unkept.append((config, failure))
            else:
                logger.error("%s; its listing kept at %s stays bound", failure, kept.listed_at.isoformat())
        if not unkept:
            return

        async def _record() -> None:
            for config, failure in unkept:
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

        Called on the start's loop when the start ends; it schedules the outcome onto the
        serving loop, where, as a reload body, :meth:`_apply_late_outcome`
        applies it only when the title's ``starting`` record waits on that very start.
        Two starts of one title overlap only across serving generations or configs (a
        rebuild, or an edit, while a late start is pending); the record waits on the one
        recorded last, so an older start's outcome never replaces it
        (:meth:`_apply_probe_outcome`). A start that ends once no serving loop is bound or
        running (``app_context`` has unbound it) leaves nothing to apply on: logged at ERROR.
        """
        title = config.title

        def apply(start: StartId, outcome: Any) -> None:
            loop = self.serving_loop()
            if loop is None or not loop.is_running():
                logger.error(
                    "MCP server '%s' finished starting after its caller stopped waiting, but no serving loop "
                    "is running to apply the outcome (%s)",
                    title,
                    outcome_text(outcome),
                )
                return
            future = asyncio.run_coroutine_threadsafe(self._apply_late_outcome(config, start, outcome), loop)
            future.add_done_callback(lambda done: _log_late_apply_failure(title, done))

        return apply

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
        return [(normalized_name(config.title, tool.name), tool) for tool in listing]

    async def _served_mcp_names(self, config: TaiMCPConfig) -> list[str]:
        """The served names of the adaptable tools in the listing this worker bound ``config``'s server from.

        A tool whose input schema the binder cannot adapt is left out. Raises
        :class:`McpListingUnavailableError` when this worker holds no listing for the title.
        """
        # Imported here: the binding package imports this lifecycle package.
        from tai42_skeleton.tools.binding.registration import adapt_mcp_tool

        pairs = self._listed_mcp_tools(config)
        # Resolved once, outside the per-tool guard, so a malformed depth setting raises.
        schema_max_depth = mcp_dispatch_settings().schema_max_depth
        served: list[str] = []
        for name, tool in pairs:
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

        Rows cover the whole listing, before the selection, and ``selected`` is the live row's
        selection. Reads the live serving generation and never starts the server, and is not
        reload-gated: a read during a bind of the title answers that bind's records as they stand.
        ``unbound_reason`` is set only for a selected row that is not bound (:func:`_unbound_reason`).
        Raises ``LookupError`` for a title not in the live manifest and
        :class:`McpListingUnavailableError` when this worker holds no listing for the title.
        """
        core = self._live_serving_core
        manifest = core._manifest
        config = next((cfg for cfg in manifest.mcp if cfg.title == title), None) if manifest is not None else None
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
        """Probe every manifest MCP server concurrently, each isolated.

        Returns ``(successes, failures)`` and never raises for one server, so a
        dead/slow MCP can't abort startup.
        """
        manifest = self._manifest
        if manifest is None or not manifest.mcp:
            return [], []

        # A RELOAD holds the reload gate while the fleet is live, so a slow or unreachable
        # server must not hold the rebuild for the whole start budget — it would stall every
        # reload-gated write and fleet-reload convergence. A rebuild waits only the short reload
        # budget; a start still in progress then is recorded ``starting`` and goes on, as a task
        # of the serving loop, up to the start budget, binding through the late-outcome apply when
        # it completes; with no serving loop bound, the start is waited out instead
        # (:func:`start_listing`). The one-time cold boot waits the whole start budget.
        wait = mcp_reload_probe_timeout() if _lifecycle.is_epoch_rebuild_in_progress() else mcp_probe_timeout()

        async def run_one(config: TaiMCPConfig):
            try:
                tools = await self._probe_mcp(config, wait=wait)
            except Exception as e:
                return config, None, e
            else:
                return config, tools, None

        results = await asyncio.gather(*(run_one(cfg) for cfg in manifest.mcp))
        successes, failures = [], []
        for config, tools, error in results:
            if error is None:
                successes.append((config, tools))
            else:
                failures.append((config, error))
        return successes, failures

    def _record_failed_mcp(self, config: TaiMCPConfig, exc: BaseException) -> None:
        """Record a failed MCP as ``unavailable`` with a credential-free failure detail, and log it.

        The shared seam of every failed-probe door (boot ``_load_mcps``, the reprobe
        loop, and the ``reload_mcp`` / ``reload_failed_mcps`` doors), so what a failure
        records is decided in one place. Stores the coarse ``unavailable`` status, a
        credential-free ``category`` (``preset_store`` / ``auth`` / ``unreachable`` /
        ``starting`` / ``error``), the redacted exception ``message``, a group's with its
        members' texts (``mcp_health.redact_probe_error`` strips URL-embedded credentials, the same way the
        dispatch-health record does) and the ``http_status`` the exception carries when it
        has one. The config itself is never stored — ``list_failed_mcps`` is LLM-callable and
        the config carries credentials — and the exception CLASS goes only to the operator
        log, not the LLM-callable record. So a 401 reads as ``auth``, never as an outage. A
        failure logs at ERROR. A ``starting`` record logs at INFO and its message adds that
        the server binds once its start lists its tools: every door that records a failure
        probes through :meth:`_probe_mcp`, whose late outcome is applied to the failed title.
        A ``starting`` record keeps the start the pending names under ``start``: the record
        waits on that start, and no older start's outcome replaces it
        (:meth:`_apply_probe_outcome`); the listing leaves ``start`` out.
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
        self._failed_mcps[config.title] = record
        if category == "starting":
            # Not a failure: the start goes on, and its outcome is applied to this record.
            logger.info(
                "MCP server '%s' still starting, recorded starting until its start completes: %s",
                config.title,
                message,
            )
            return
        logger.error(
            "MCP server '%s' unavailable — skipped, recorded for reload (category=%s class=%s http_status=%s): %s",
            config.title,
            category,
            type(exc).__name__,
            http_status,
            message,
        )

    def _missing_tools_ignore(self) -> frozenset[str]:
        """Return the tool names an MCP server was to provide that are legitimately absent.

        Three kinds, so ``tools.validation`` must not raise for them: the names the failed
        MCP servers were to provide (the servers are down), which are their include names and
        the extended tools under their served prefix that their selection admits and no
        ``tools`` entry includes; the names the binder left to a
        stored preset (the preset binds the name when the stored presets register); and the
        include names of a bound server that it did not bind for any other reason — the
        server's listing did not carry them (the advertised-tools read reports them as
        ``unadvertised``) or the binder skipped them for an unusable input schema (logged
        loudly at the bind and reported as ``unusable_schema``) — unless a ``tools`` entry
        includes the same name. The failed-server names match by the name alone, so validation
        is slightly under-strict for another server's missing tool whose name also carries a
        failed server's prefix — collisions are unlikely and not crashing wins.
        """
        ignore: set[str] = set()
        title_map = getattr(self._manifest, "include_title_mcp_tools_map", {}) or {}
        exclude_map = getattr(self._manifest, "exclude_title_mcp_tools_map", {}) or {}
        module_map = getattr(self._manifest, "include_module_tools_map", {}) or {}
        module_includes: set[str] = set().union(*module_map.values())
        extended = set(getattr(self._manifest, "tool_extensions", {}) or {}) - module_includes
        for title in self._failed_mcps:
            include = title_map.get(title, frozenset())
            exclude = exclude_map.get(title, frozenset())
            ignore |= set(include)
            ignore |= {
                name
                for name in extended
                if normalized_name(title, name) == name and selection_admits(name, include, exclude)
            }
        for names in self._mcp_preset_conflicts.values():
            ignore |= names
        for title, bound in self._mcp_bound_tools.items():
            unbound = set(title_map.get(title, set())) - bound - self._mcp_preset_conflicts.get(title, set())
            ignore |= unbound - module_includes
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
        failing_since}}}`` (consumed by ``GET /api/mcp-status``). ``health`` covers
        every bound and failed title; a never-called MCP carries the block at its
        empty values. The four fields are this worker's passive dispatch health —
        per-process, so a fleet report reads each worker's own.

        Reads race a reload a backend job drives on its own thread, mutating ``_mcp_bound_tools`` (this
        read is deliberately not reload-gated, so status keeps answering
        mid-reload), so the dict and each per-title tool set are snapshot-copied
        — single C-level ops, atomic under the GIL — before iterating.
        """
        bound = {title: sorted(set(tools)) for title, tools in dict(self._mcp_bound_tools).items()}
        failed = self._list_failed_mcps()
        titles = set(bound) | {row["title"] for row in failed}
        return {
            "bound": bound,
            "failed": failed,
            "health": {title: mcp_health.snapshot(title) for title in sorted(titles)},
        }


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
