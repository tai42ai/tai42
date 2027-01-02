"""Reset the process registries and drive the per-epoch rebuild (start/reload)."""

import logging
from collections.abc import Sequence
from typing import Any

from fastmcp.prompts import Prompt
from fastmcp.resources import Resource
from fastmcp.resources.template import ResourceTemplate
from fastmcp.server.providers import LocalProvider
from fastmcp.tools import Tool
from tai42_contract.app import tai42_app
from tai42_kit.access_control.registry import reset_registry as reset_identity_registry
from tai42_kit.accounts.registry import reset_registry as reset_accounts_registry
from tai42_kit.backend.stored_schedules import reset_registry as reset_schedule_store_registry
from tai42_kit.doors import reset_registry as reset_door_registry
from tai42_kit.utils.data.jq_library_provider import bind_library_provider

from tai42_skeleton.app.applied_env import applied_env_keys
from tai42_skeleton.app.boot_rules import (
    require_apply_window_covers_drain,
    require_bus_for_backend,
    require_bus_for_workers,
    require_hooks_store_for_backend,
    require_hooks_store_for_workers,
    require_sub_mcp_store_for_workers,
)
from tai42_skeleton.app.kind_status import collect_kind_status, summary_line, warn_if_noop_monitoring
from tai42_skeleton.app.lifecycle.manifest_imports import prepare_manifest_imports
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.connectors import connect_ask_steps, connection_steps
from tai42_skeleton.connectors.providers.registry import reset_registry
from tai42_skeleton.extensions import ExtensionRegistry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.middleware.rate_limit import warn_if_rate_limiting_off
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.publications.kinds import reset_page_kind_registry
from tai42_skeleton.sessions.kind_registry import reset_kind_registry
from tai42_skeleton.settings.owned_settings import refuse_unknown_owned_applied_env
from tai42_skeleton.tools.binding.surface import remove_surface_tool
from tai42_skeleton.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


class BootMixin(LifecycleState):
    """Lifecycle mixin that boots the app: claims the global handle and brings up the manifest's components."""

    async def start(self, manifest: Manifest):
        """Boot the app from ``manifest``: claim the global ``tai42_app`` handle and bring up its components."""
        # Booting is the composition root: this is where the running impl claims
        # the global ``tai42_app`` handle. Constructing a ``TaiMCP`` must not — only
        # start()/app_context binds, so building a throwaway app can't hijack it. The kit's
        # jq library provider is claimed the same way.
        tai42_app.bind(self)
        bind_library_provider(self._jq_library)
        # Before any store read of the build and before any manifest module imports: put
        # the plugin layer on ``sys.path``, refuse a loaded plugin whose required platform
        # feature is off, and gate the schema — a pending or diverged chain refuses with the
        # ``tai db migrate`` fix named, rather than failing deeper on a missing table. A
        # chain whose component database is not configured is not checked, so an all-off
        # deployment is a no-op. The returned package→dist snapshot serves every compat
        # verdict of the build.
        installed = await prepare_manifest_imports(manifest)
        self._manifest = manifest
        # Every per-title MCP record restarts empty, so this start's binds and failures are
        # the only ones the generation reports.
        self._failed_mcps = {}
        self._mcp_bound_tools = {}
        self._mcp_listed_tools = {}
        self._mcp_skipped_tools = {}
        self._mcp_bound_listed_at = {}
        self._mounted_servers = {}
        self._serving_core._manifest_handlers.clear()
        self._reset_declaration_registries()

        # Drop the cached resource manager: a reload re-imports the storage
        # module and rebuilds the storage provider, so a stale cache would keep
        # rendering against (and pin open) the previous provider's pool.
        self._resource_manager_cache = None

        # Clear the connector registry's write-target generation before
        # _initialize_components() re-registers the manifest's ``connectors`` entries
        # during boot/reload; the registry's duplicate guard would otherwise crash on
        # the re-registration. During an epoch build this clears the fresh STAGED
        # generation (the live catalog stays untouched); at boot the committed map.
        reset_registry()

        # Clear the write-target generations of the connect-ask steps and the connection steps: each
        # module that registers a step registers it again on this pass's import.
        connect_ask_steps.reset_registry()
        connection_steps.reset_registry()

        # Clear the agent-kind registry's write-target generation: each agents-module import of
        # this pass registers its item's kind again.
        reset_kind_registry()

        # Clear the page-kind registry's write-target generation: each module that registers a page
        # kind registers it again on this pass's import.
        reset_page_kind_registry()

        # Clear the identity-provider registry's write-target generation before
        # _initialize_components() re-imports the manifest's identity-plugin modules,
        # which re-run their module-level register_identity_provider(...) calls.
        # The skeleton ships NO concrete identity provider: a deployment names one
        # in its manifest lifecycle_modules, which _initialize_components
        # imports below — that import-only registration is the sole home, exactly as
        # the shared_secret webhook verifier registers.
        reset_identity_registry()

        # Clear the accounts-provider registry beside the identity reset: an accounts
        # provider registers into BOTH registries on import, so without this mirror an
        # in-process reload would clear identity but not accounts, and the duplicate
        # guard in register_accounts_provider would crash the reload once an accounts
        # plugin is installed.
        reset_accounts_registry()

        # Clear the door registry's write-target generation: this pass declares every door again
        # (the declaring step, then each route-registering module at its import), so a door whose
        # declarer the pass no longer runs is gone from the generation it builds.
        reset_door_registry()

        # Clear the schedule store's write-target generation: a scheduling backend registers its store
        # again on this pass's import, so one the manifest no longer names leaves none.
        reset_schedule_store_registry()

        # Empty the sub-MCP mounts of the generation being built, for this pass's modules and
        # handlers to register its own. The serving generation keeps its mounts until the swap.
        self._mcp_sub_app_router.reset()

        # Clear the live tool/prompt/resource/template surface before
        # _initialize_components() re-imports the manifest modules and re-fires their
        # module-level @tai42_app.tools.tool (and any module-registered prompt /
        # resource / resource-template) decorators, so each re-registration lands in
        # a clean surface and never trips on_duplicate="error". Mirrors the
        # agent/webhook/channel/identity resets above: tools are the same
        # shape (a module decorator re-fired every reload), so they get the same
        # reset-before-reimport treatment rather than relying on the CALLER's removal
        # being atomic with the reimport — an interleaving reload whose caller-side
        # removal had not fully cleared the surface would otherwise re-add a
        # still-present tool and crash the reload with "Component already exists".
        await self._reset_component_surface()

        # Clear the operation registry's write-target generation before
        # _initialize_components() re-imports the router modules, which re-fire their
        # module-level @operation decorators; without this a reload would trip the
        # duplicate-name guard. During an epoch build this clears the fresh STAGED
        # generation and the replay/route-attach/projection below all read it, so the
        # live committed surface keeps answering authz/dispatch against a complete
        # generation the whole time — no unsettled window on the request path. At
        # boot it clears the committed map.
        operation_registry.clear()

        # Clear the route registry's write-target generation before the routers
        # re-attach: an epoch build clears the fresh STAGED generation (the served
        # surface stays untouched); at boot the committed one. The re-import below and
        # the serving app's mounts repopulate it, so an uninstalled/remapped route leaves
        # the served generation by simply not re-registering.
        route_registry.reset_generation()

        self._initialize_registries()
        await self._initialize_components(installed)

        # Every plugin is imported now, so every settings group is registered: the env this
        # boot or reload applied refuses when it names an unknown setting under an owned prefix
        # (a reload's build is then discarded and the live epoch keeps serving).
        refuse_unknown_owned_applied_env(applied_env_keys())

        logger.info("[tools]")
        for t in sorted((await self._registry_names())["tool"]):
            logger.info(f"\t. {t}")

        # The pluggable-kind summary: one line per kind's live active/default/off
        # state (a broken registry raises here and fails the boot, never a silent
        # partial table), plus the once-per-process warning when NoOp monitoring is
        # the active recorder — the point where "not configured" becomes
        # distinguishable from "no traffic".
        kind_rows = collect_kind_status()
        logger.info("[kinds]")
        for row in kind_rows:
            logger.info(f"\t. {row.kind}: {summary_line(row)}")
        warn_if_noop_monitoring(kind_rows, logger)
        # The public routes run unthrottled when no Redis backs the rate limiter —
        # one loud once-per-process WARNING here (never a boot refusal).
        warn_if_rate_limiting_off(logger)

    def _reset_declaration_registries(self) -> None:
        """Empty every registry the manifest's modules fill on import, before they are re-imported."""
        # Reset so a dropped webhook verifier doesn't linger across update()/reload
        # — the manifest's verifier modules re-run their register() call each
        # start().
        self._webhook_verifier_registry.reset()

        # Reset so a dropped channel doesn't linger across update()/reload — the
        # manifest's channel modules re-run their register() call each start().
        # Mirrors the webhook-verifier reset above.
        self._channel_registry.reset()

        # Reset so a dropped owned kind doesn't linger across update()/reload — the modules
        # that register a kind re-run their register() call each start().
        self._ownership_registry.reset()

        # Reset so a dropped preset write validator doesn't linger across
        # update()/reload — the manifest's tool modules re-run their
        # register_write_validator() call each start(). Mirrors the resets above.
        self._write_validator_registry.reset()

        # Reset so a dropped preset activation cascade doesn't linger across
        # update()/reload — the manifest's tool modules re-run their
        # register_activation_cascade() call each start().
        self._activation_cascade_registry.reset()

        # Reset so a dropped conversation target validator doesn't linger across
        # update()/reload — the manifest's plugin modules re-run their
        # register_target_validator() call each start(). Mirrors the reset above. The
        # platform's own bind rules are plain code in the route bind check, not a registry
        # entry, so there is nothing of the platform's to re-register here.
        self._target_validator_registry.reset()

        # Reset the per-base-tool preset input-schema support + registration-tier
        # declarations alongside the write validator, for the same reload reason. The
        # tier registry backs both the authoring gate and the run-time fence.
        self._input_schema_support_registry.reset()
        self._registration_tier_registry.reset()

        # Reset so a dropped tool- or template-references declaration doesn't linger
        # across update()/reload — the manifest's tool modules re-run their
        # @app.tools.tool(tool_refs=..., template_refs=...) decorator each start().
        self._tool_refs_registry.reset()
        self._template_refs_registry.reset()

        # Reset the per-tool door-extras declarations for the same reload reason — a
        # dropped @app.tools.tool(extras_keys=...) declaration must not keep admitting an
        # extras key a tool no longer reads.
        self._tool_extras_registry.reset()

        # Reset the bound pausing-tool names for the same reload reason — a dropped
        # pause declaration must not keep a tool on the pausing side.
        self._tool_pause_registry.reset()

        # Reset the declared run kinds likewise — a dropped declaration must not keep a tool's kind.
        self._tool_run_kind_registry.reset()

        # Reset the rename-referee collection and the declared-preset-seed registry
        # alongside the registries above: a reload re-imports the plugin modules (which
        # re-run their register_rename_referee/register_seed calls) and the
        # platform-internal referees re-arm through their startup/reload handler, so a
        # stale referee or a dropped seed never lingers across update()/reload.
        self._rename_referee_registry.reset()
        self._rename_cascade_registry.reset()
        self._delete_referee_registry.reset()
        self._delete_cascade_registry.reset()
        self._detach_referee_registry.reset()
        self._template_delete_referee_registry.open()
        self._seed_registry.reset()

        # Reset the state store's consumer-owned registries (attach validators, attach
        # reconcilers, consumer listers, template seeds) alongside the registries above: a
        # reload re-imports the plugin modules (which re-run their register_attach_validator/
        # register_attach_reconciler/register_consumer_lister/register_template_seed calls), so a
        # stale validator, reconciler, lister or seed never lingers.
        self._states_attach_validators.reset()
        self._states_attach_reconcilers.reset()
        self._states_consumer_listers.reset()
        self._states_template_seeds.reset()

    async def _reload_registries(self, manifest: Manifest) -> dict[str, Any]:
        """Re-initialise the process registries from ``manifest`` and run the per-epoch handler list ONCE.

        The rebuild step the epoch build+swap primitive calls.
        The proposed env is already live in ``os.environ`` and the settings caches
        were cleared by the primitive, so this resolves every settings read under the
        env about to be persisted. It raises loudly on ANY failure so the
        primitive discards the half-built epoch and restores the env — there is no
        restore-on-failure dance here (the primitive owns the discard).
        """
        # Reload-time re-check of the backend-needs-bus invariant, BEFORE the
        # registries rebuild: a reload whose new manifest registers a backend while
        # the bus is unconfigured is refused here (an env-materialized backend or an
        # out-of-band manifest edit). The shared-config rule is boot-fixed env, no reload twin.
        require_bus_for_backend(manifest)
        # The same reload-time re-check for the backend-needs-hooks-store invariant.
        require_hooks_store_for_backend(manifest)
        # Reload-time re-check of the workers-need-bus and workers-need-shared-stores invariants
        # under the env about to be persisted: a multi-worker server never rebuilds without the
        # bus or onto an in-memory store.
        require_bus_for_workers()
        require_sub_mcp_store_for_workers()
        require_hooks_store_for_workers()
        # Reload-time re-check of the apply-window invariant under the env about to be
        # persisted: a window below the retire's drain floor is refused before the rebuild.
        require_apply_window_covers_drain()
        await self.start(manifest)
        await self._run_handlers(self._epoch_handlers(), raise_on_error=True)
        # Audit the STAGED route generation before the build commits it: fail the rebuild
        # loudly if a plugin still declared in the manifest lost every one of its routes on
        # the re-import, so the atomic swap never installs a route-dropping epoch (the old
        # epoch keeps serving on the raise).
        self._audit_plugin_routes_preserved()
        return {"status": "ok"}

    def _audit_plugin_routes_preserved(self) -> None:
        """Assert the epoch rebuild kept the routes of every still-declared plugin.

        The loud guard against a silent route unmount. ``expected_owners`` is the plugin owner
        identity of each route-declaring mount binding this build resolved (a plugin
        dropped from the manifest, or bound route-less, is absent, so its legitimately-gone
        routes never trip the guard). Uses the ONE owner-identity source ``custom_route``
        stamps rows under, so the two never drift.
        """
        from tai42_skeleton.app.http import plugin_owner

        expected_owners = {
            plugin_owner(binding) for binding in (self._mount_map or {}).values() if binding.declared_routes
        }
        route_registry.audit_plugin_routes_preserved(expected_owners)

    def _initialize_registries(self):
        if self._manifest is None:
            raise RuntimeError("TaiMCP is not started — call start()/app_context first.")
        self._tool_registry = ToolRegistry(
            requested_tools=self._manifest.tools_list,
            tool_extensions=self._manifest.tool_extensions,
        )
        self._extension_registry = ExtensionRegistry(self._tool_registry.used_extensions)

    async def _reset_component_surface(self) -> None:
        """Clear every tool / prompt / resource / resource template off the live ``local_provider``.

        Called at the top of ``start()`` (before ``_initialize_components``
        re-imports the manifest modules) so a module-level ``@tai42_app.tools.tool``
        — or any module-registered prompt / resource / resource-template — decorator
        that re-fires on the reimport always adds into a clean surface, never
        tripping ``on_duplicate="error"``.

        Enumerates the provider's OWN stored components through the provider's public
        listings, deliberately NOT the server ``list_*`` views: those filter (enabled /
        visibility / auth) and synthesize (prefab renderer resources computed on demand,
        resident on no provider), so a filtered-out component would survive the reset and
        re-collide on the re-fire, and a synthetic resource URI has nothing to remove and
        would raise. The provider listings return every stored component, disabled ones
        included, after the provider's own transforms — and the skeleton adds none to its
        provider — which is exactly the set the re-fired decorators (re-)populate. Names /
        URIs are de-duplicated so a versioned/unversioned mix cannot double-remove one name
        (``remove_*`` clears all versions by name in one call).
        """
        provider = self._fast_mcp.local_provider
        tools, prompts, resources, templates = await _provider_surface(provider)
        for name in {tool.name for tool in tools}:
            remove_surface_tool(self._fast_mcp, name)
        for name in {prompt.name for prompt in prompts}:
            provider.remove_prompt(name)
        for uri_template in {template.uri_template for template in templates}:
            provider.remove_template(uri_template)
        for uri in {str(resource.uri) for resource in resources}:
            provider.remove_resource(uri)

    async def _registry_names(self) -> dict[str, set[str]]:
        """Snapshot the live server's tool / prompt / resource names.

        Used by ``start()``'s tool log. Keyed by the SINGULAR kind. The registry's own snapshot, so
        no listing middleware (a caller's reach) runs on it.
        """
        return {
            "tool": {t.name for t in await self._fast_mcp.list_tools(run_middleware=False)},
            "prompt": {p.name for p in await self._fast_mcp.list_prompts()},
            "resource": {str(r.uri) for r in await self._fast_mcp.list_resources()},
        }


async def _provider_surface(
    provider: LocalProvider,
) -> tuple[Sequence[Tool], Sequence[Prompt], Sequence[Resource], Sequence[ResourceTemplate]]:
    """Every stored tool, prompt, resource and resource template of ``provider``, through its public listings."""
    return (
        await provider.list_tools(),
        await provider.list_prompts(),
        await provider.list_resources(),
        await provider.list_resource_templates(),
    )
