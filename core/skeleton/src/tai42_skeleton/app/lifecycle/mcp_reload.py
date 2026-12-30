"""Targeted single-MCP reload/deregister and the dependent-preset reconcile."""

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from tai42_contract.manifest import TaiMCPConfig

from tai42_skeleton.app import lifecycle as _lifecycle
from tai42_skeleton.app.lifecycle.component_import import take_up_connectors
from tai42_skeleton.app.lifecycle.mcp_probe import skipped_rows
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.connectors.command_entry import CommandServerEntry
from tai42_skeleton.connectors.managed_listing import served_prefix
from tai42_skeleton.connectors.store.listing_store import listing_store_configured
from tai42_skeleton.connectors.token_injection import evict_pooled_sessions
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.mcp_start import StartId
from tai42_skeleton.tools.naming import normalized_name

logger = logging.getLogger(__name__)


def _unknown_server(title: str) -> dict[str, Any]:
    """The answer for a title of no server."""
    return {
        "title": title,
        "status": "error",
        "error": f"Unknown MCP '{title}' — no manifest entry and no connector's server has that title.",
    }


class McpReloadMixin(LifecycleState):
    """Targeted single-MCP reload/deregister and the dependent-preset reconcile methods."""

    async def _reload_mcp(self, title: str, *, ask_server: bool = True) -> dict[str, Any]:
        """Re-read the MCP server ``title``, probe it and, if viable, (re)attach its tools.

        A manifest entry is re-read from the manifest, a connector's mounted server with its settings
        and its kept listing from the store.

        ``ask_server`` (the reload route's) asks a managed entry's server even where a listing of it
        is kept; without it a kept listing binds with no request (the fleet op a connection's act
        fires). Answers ``{"title", "status"}``: ``error`` (with an ``error`` message) for a title of
        no server, ``unavailable`` when the probe fails, and otherwise
        :meth:`_apply_reloaded_mcp`'s ``ok`` result. On a probe failure the server is
        re-recorded in ``list_failed_mcps`` and its existing tools are left intact (transient
        blips self-heal). A bind that fails after a good probe is recorded there too and
        propagates (:meth:`_bind_probed_mcp`); it can leave the set partially updated — rerun
        after fixing the config. Only a successful reload replaces tools.
        """
        self._refresh_manifest_mcp()
        await self._refresh_mounted_servers([title])
        return await self._attach_mcp(title, ask_server=ask_server)

    async def _refresh_mounted_servers(self, titles: Iterable[str]) -> None:
        """Re-read, with their settings and kept listings, the servers of each connector ``titles`` name one of."""
        held = self._mounted_servers
        for connector_id in {held[title].ref.connector_id for title in titles if title in held}:
            held.update(await take_up_connectors(connector_id))

    async def _attach_mcp(self, title: str, *, ask_server: bool) -> dict[str, Any]:
        """Probe the server ``title`` as the generation holds it and bind its tools (:meth:`_reload_mcp`'s answers)."""
        config = self._server_configs().get(title)
        if config is None:
            return _unknown_server(title)
        try:
            tools = await self._probe_mcp(config, ask_server=ask_server)
        except Exception as e:
            self._record_failed_mcp(config, e)
            return {"title": title, "status": "unavailable"}

        return await self._bind_probed_mcp(title, config, tools)

    async def _remount_connector(self, connector_id: str) -> list[dict[str, Any]]:
        """Re-read the connector ``connector_id`` and mount, re-mount or unmount its servers here.

        The caller holds the reload gate. A server binds from its kept listing with no request; one the
        connector no longer has is detached. One server's failed bind, logged and answered ``error``,
        leaves the others' results. Answers one result per server.
        """
        servers = await take_up_connectors(connector_id)
        held = [title for title, server in self._mounted_servers.items() if server.ref.connector_id == connector_id]
        results: list[dict[str, Any]] = []
        for title in held:
            if title not in servers:
                del self._mounted_servers[title]
                results.append(await self._deregister_mcp(title))
        self._mounted_servers.update(servers)
        return results + await self._attach_from_kept(servers)

    async def _attach_from_kept(self, titles: Iterable[str]) -> list[dict[str, Any]]:
        """Attach each of ``titles``, with no request to a server whose listing is kept, one at a time.

        A bind that fails (recorded as the title's failure) is logged with its trace and answered coarsely
        (``error``) so it does not lose the other titles' results.
        """
        results: list[dict[str, Any]] = []
        for title in titles:
            try:
                results.append(await self._attach_mcp(title, ask_server=False))
            except Exception:
                logger.error("binding MCP %r from its kept listing failed", title, exc_info=True)
                results.append({"title": title, "status": "error"})
        return results

    def _bind_listing(self, config: TaiMCPConfig, tools: list[Any]) -> None:
        """Bind the server of ``config`` from its listing ``tools``; a mounted server is then held with it."""
        server = self._mounted_servers.get(config.title)
        if server is not None:
            self._mcp_bound_listed_at[config.title] = server.listed_at
            # With no store configured no listing is kept, and the server is held as a read of it answers.
            if listing_store_configured():
                self._mounted_servers[config.title] = replace(server, kept_tools=list(tools))
        self._mcp_tools(config, tools)

    async def _apply_probe_outcome(
        self, title: str, config: TaiMCPConfig, outcome: Any, *, awaited: StartId | None
    ) -> dict[str, Any] | None:
        """Apply one probe outcome of a failed server: bind its listed tools, or record its failure.

        The one apply seam of every door that probes a failed server and applies the outcome
        under the reload gate — the re-probe loop, the ``reload_failed_mcps`` door and a late
        start (:meth:`_apply_late_probe`); the caller holds the gate. ``outcome`` is the
        listed tools or the probe's exception. ``awaited`` is the start the title's failed
        record waited on when the outcome's start was launched — a late start passes its own
        start, a door that probes from a snapshot passes the snapshot's — so a record written
        meanwhile for a newer start is never replaced by an older start's outcome. It applies
        only while ``title`` is still failed, its record still waits on ``awaited``, and it is
        still a server of the generation with the ``config`` that was probed: a concurrent
        reload/deregister/edit or a newer start may have cleared, replaced, removed or changed
        it meanwhile, and a stale outcome is not applied (``None``, logged with the reason);
        when the record still waits on ``awaited`` — its row was removed or edited while the
        start ran — the record is rewritten to say the start ended, so it no longer reads
        ``starting`` and a re-probe probes the current config. A failure is recorded
        through ``_record_failed_mcp``; tools bind through :meth:`_bind_probed_mcp`, and a
        failure of that bind is logged with its trace and answered coarsely (``error``) so it
        does not lose the other titles' results.
        """
        mcp_map = self._server_configs()
        skipped = self._probe_outcome_skip_reason(title, config, awaited, mcp_map)
        if skipped is not None:
            logger.info("MCP server %r: probe outcome not applied — %s", title, skipped)
            if awaited is not None and self._start_awaited_by(title) is awaited:
                self._record_start_ended_unapplied(config, skipped, re_probed=title in mcp_map)
            return None
        if isinstance(outcome, BaseException):
            self._record_failed_mcp(config, outcome)
            return {"title": title, "status": "unavailable"}
        try:
            return await self._bind_probed_mcp(title, config, outcome)
        except Exception:
            logger.error("applying the probed MCP %r failed after its probe", title, exc_info=True)
            return {"title": title, "status": "error"}

    async def _bind_probed_mcp(self, title: str, config: TaiMCPConfig, tools: list[Any]) -> dict[str, Any]:
        """Bind the tools a good probe of ``title`` listed, recording a failure of that bind.

        The bind seam of the two doors that probe a server and apply its listing: the
        single-server reload and :meth:`_apply_probe_outcome`. Answers
        :meth:`_apply_reloaded_mcp`'s result. A bind that raises is recorded as the title's
        failure through ``_record_failed_mcp`` and propagates, so the failure reads back from the
        title's failed record.
        """
        try:
            return await self._apply_reloaded_mcp(title, config, tools)
        except Exception as exc:
            self._record_failed_mcp(config, exc)
            raise

    def _probe_outcome_skip_reason(
        self, title: str, config: TaiMCPConfig, awaited: StartId | None, mcp_map: dict[str, TaiMCPConfig]
    ) -> str | None:
        """Why a probe outcome of ``title`` probed with ``config`` is not applied now; ``None`` when it is."""
        if title not in self._failed_mcps:
            return "the server is not recorded failed"
        waits_on = self._start_awaited_by(title)
        if waits_on is not awaited:
            if waits_on is None:
                return "its failed record waits on no start"
            return "its failed record waits on another start"
        current = mcp_map.get(title)
        if current is None:
            return "removed while probed"
        if current != config:
            return "its config was edited while probed"
        return None

    def _record_start_ended_unapplied(self, config: TaiMCPConfig, reason: str, *, re_probed: bool) -> None:
        """Record that the start a ``starting`` record waited on ended without its outcome being applied."""
        message = f"MCP server '{config.title}' start ended but its outcome was not applied: {reason}"
        if re_probed:
            message += "; it is re-probed with its current config"
        self._record_failed_mcp(config, RuntimeError(message))

    def _bound_listing(self, title: str) -> dict[str, Any]:
        """Every tool name ``title`` binds now, with what its server lists the tool as (``None`` for a branch)."""
        # Of two listed tools of one served name the first is the one bound.
        prefix = served_prefix(self._mounted_servers, title)
        listed = {normalized_name(prefix, tool.name): tool for tool in reversed(self._mcp_listed_tools.get(title, []))}
        return {name: listed.get(name) for name in self._mcp_bound_tools.get(title, ())}

    async def _apply_reloaded_mcp(self, title: str, config: TaiMCPConfig, tools: list[Any]) -> dict[str, Any]:
        """Rebind a freshly-probed MCP server's tools, telling the connected clients where that changes them.

        A rebind that fails part way has changed them too.
        """
        before = self._bound_listing(title)
        try:
            return await self._rebind_mcp(title, config, tools)
        finally:
            if self._bound_listing(title) != before:
                await self._session_registry.emit_list_changed("tool")

    def _bound_from_its_listing(self, title: str, config: TaiMCPConfig) -> bool:
        """Whether ``config`` is a command server's, bound here before from the kept listing it is held with."""
        server = self._mounted_servers.get(title)
        return (
            isinstance(config, CommandServerEntry)
            and server is not None
            and title in self._mcp_bound_listed_at
            and self._mcp_bound_listed_at[title] == server.listed_at
        )

    async def _rebind_mcp(self, title: str, config: TaiMCPConfig, tools: list[Any]) -> dict[str, Any]:
        """Bind a freshly-probed MCP server's tools and reconcile dependent presets.

        The registry-mutating half of a reload, split from the probe. This half
        synchronously rewrites the process-wide tool registry and then awaits the
        preset reconcile, so two servers applying at once would interleave one server's
        bind with the other's reconcile. ``_reload_failed_mcps`` therefore probes servers
        concurrently but calls this ONE server at a time; the single-server reload calls
        it once.
        """
        # Heal the entry this reload manages: drop every pooled dispatch session of this title, one
        # per caller's credential, so each caller's next dispatch builds a fresh one. The pools are
        # per event loop; this runs on the serving loop, whose pool dispatch uses. A command server's
        # processes end only at a bind that follows a listing: bound again from the same one, they serve on.
        if not self._bound_from_its_listing(title, config):
            await evict_pooled_sessions(title, _lifecycle.FastMCPClient())

        # Clean reload: drop any tools this MCP previously bound, then rebind.
        old_bound = set(self._mcp_bound_tools.get(title, set()))
        for name in sorted(old_bound):
            try:
                self._tool_binding.remove_tool(name)
            except Exception:
                logger.warning("reload_mcp: could not remove stale tool %s", name, exc_info=True)

        self._bind_listing(config, tools)
        new_bound = set(self._mcp_bound_tools.get(title, set()))

        # Symmetry with _deregister_mcp: a tool this MCP no longer serves must ALSO
        # leave the base registry, or a re-probed server drops T from the wire while
        # T lingers in _requested_tools/_tools (its self-entry keeps it out of
        # missing_tools) — a registry-derived surface stays stale until a full
        # reload.
        for name in sorted(old_bound - new_bound):
            self._tool_registry.unregister_tool_base(name)

        await self._reconcile_after_mcp_reload(title, old_bound, new_bound)

        self._failed_mcps.pop(title, None)
        result: dict[str, Any] = {
            "title": title,
            "status": "ok",
            "tools": sorted(new_bound),
        }
        skipped = self._mcp_skipped_tools.get(title, {})
        if skipped:
            result["skipped_tools"] = skipped_rows(skipped)
        return result

    async def _reconcile_after_mcp_reload(self, title: str, old_bound: set[str], new_bound: set[str]) -> None:
        """Reconcile dependent presets after a targeted MCP reload rebinds ``title``'s tools.

        Runs after the vanished-tool unregistration has settled the base
        registry. A preset over a base this MCP rebound is a ``TransformedTool`` whose closure
        still holds the OLD wrapper/config, so it is re-registered from its in-memory
        spec to track the freshly-bound base; a preset whose base vanished across the
        reload is quarantined (its store row surfaces as ``conflicted``).
        ``old_bound`` / ``new_bound`` are the tool names this MCP bound before and
        after the rebind,
        so their union is exactly the set of bases whose bindings changed.
        """
        await self.preset_manager.reconcile_bases(old_bound | new_bound)

    async def _reload_failed_mcps(self) -> list[dict[str, Any]]:
        """Re-probe every currently-failed MCP concurrently, asking each server, then apply the binds one at a time.

        Probing is network-bound and mutates no shared state, so all servers are
        probed at once — N down servers cost ~one probe timeout, not N. Applying a
        probe result rewrites the process-wide tool/preset registry and awaits the
        reconcile, so applications are serialized: running two at once would interleave
        one server's bind with another's reconcile. Titles, and the start each failed record waits on, are
        snapshotted before any mutation; each outcome applies through
        :meth:`_apply_probe_outcome`.
        """
        self._refresh_manifest_mcp()
        mcp_map = self._server_configs()
        titles = list(self._failed_mcps.keys())
        awaited = {t: self._start_awaited_by(t) for t in titles}
        known = [t for t in titles if t in mcp_map]
        unknown = [t for t in titles if t not in mcp_map]

        probes = await asyncio.gather(
            *(self._probe_mcp(mcp_map[t], ask_server=True) for t in known), return_exceptions=True
        )

        out: list[dict[str, Any]] = []
        for title, probe in zip(known, probes, strict=True):
            result = await self._apply_probe_outcome(title, mcp_map[title], probe, awaited=awaited[title])
            if result is not None:
                out.append(result)
        out.extend(_unknown_server(title) for title in unknown)
        return out

    async def _bind_listed_titles(self, titles: list[str]) -> list[dict[str, Any]]:
        """Bind each of ``titles`` from its kept listing, whether bound or failed here before, one at a time.

        The fleet op a connection's act fires for the servers it listed; the caller holds the reload
        gate. The manifest and the listed connectors are re-read once.
        """
        self._refresh_manifest_mcp()
        await self._refresh_mounted_servers(titles)
        return await self._attach_from_kept(titles)

    async def _deregister_mcp(self, title: str) -> dict[str, Any]:
        """Detach one MCP server's tools and close its pooled sessions — the removal counterpart of ``reload_mcp``.

        Idempotent: a process that never bound the title reports ``absent``, not an error. A session
        with a call running, or still connecting for one, closes when that call ends. A call that
        connects after this with a config it already held keeps its session until the next config
        reload or the stop. A failed close raises, the tools already gone.
        """
        self._refresh_manifest_mcp()
        bound = sorted(self._mcp_bound_tools.pop(title, set()))
        self._mcp_listed_tools.pop(title, None)
        self._mcp_skipped_tools.pop(title, None)
        self._mcp_bound_listed_at.pop(title, None)
        failed = self._failed_mcps.pop(title, None) is not None
        # The title ceases to exist here — clear its passive health so a removed
        # MCP leaves no residue behind in the process-wide store.
        mcp_health.forget(title)
        if not bound and not failed:
            return {"title": title, "status": "absent"}
        for name in bound:
            try:
                self._tool_binding.remove_tool(name)
            except Exception:
                logger.warning("deregister_mcp: could not remove tool %s", name, exc_info=True)
            self._tool_registry.unregister_tool_base(name)
        # Reconcile presets that depended on the just-removed bases: a dependent
        # preset is quarantined (its store row surfaces as ``conflicted``) — no
        # dependent preset is left bound to a base that no longer exists.
        if bound:
            await self.preset_manager.reconcile_bases(set(bound))
            await self._session_registry.emit_list_changed("tool")
        # Last, so a close that fails leaves no tool bound.
        await evict_pooled_sessions(title, _lifecycle.FastMCPClient())
        return {"title": title, "status": "ok", "removed": bound}
