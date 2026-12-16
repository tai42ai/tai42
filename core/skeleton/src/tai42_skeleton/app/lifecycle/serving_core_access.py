"""Read/write the serving core of the generation the calling work belongs to, through forwarding accessors.

Build work resolves the core of the epoch under construction; every other work resolves the
live epoch's core, or the boot scaffold while no epoch is installed.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP
from tai42_contract.access_control.identity import IdentityProvider

from tai42_skeleton.app.epoch import current_epoch_or_none, epoch_being_built
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.extensions import ExtensionRegistry
from tai42_skeleton.tools import ToolRegistry

if TYPE_CHECKING:
    import mcp
    from tai42_contract.conversations import TargetBindValidator

    from tai42_skeleton.agent.binding import AgentBinding
    from tai42_skeleton.app.http import HttpSurface
    from tai42_skeleton.app.server import ServingCore
    from tai42_skeleton.app.sessions import SessionRegistry
    from tai42_skeleton.backend.registry import BackendHolder
    from tai42_skeleton.backup import BackupRegistry
    from tai42_skeleton.channels.registry import ChannelRegistry
    from tai42_skeleton.conversations.target_validators import TargetBindValidatorRegistry
    from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.presets.base_tool_config import PresetInputSchemaSupportRegistry
    from tai42_skeleton.presets.manager import PresetManager
    from tai42_skeleton.presets.seeds import PresetSeedRegistry
    from tai42_skeleton.presets.write_validators import PresetWriteValidatorRegistry
    from tai42_skeleton.sandbox import SandboxHolder
    from tai42_skeleton.states.seeds import StateTemplateSeedRegistry
    from tai42_skeleton.states.service import (
        StatesAttachReconcilerRegistry,
        StatesAttachValidatorRegistry,
        StatesConsumerListerRegistry,
        StatesService,
    )
    from tai42_skeleton.storage.prefix_marks import PrefixMarkRegistry
    from tai42_skeleton.template import ResourceManager
    from tai42_skeleton.template.delete_referees import TemplateDeleteRefereeRegistry
    from tai42_skeleton.tools import (
        TemplateRefsRegistry,
        ToolExtrasRegistry,
        ToolPauseRegistry,
        ToolRefsRegistry,
        ToolRetryRegistry,
        ToolTierRegistry,
    )
    from tai42_skeleton.tools.binding import ToolBinding
    from tai42_skeleton.tools.delete_cascades import ToolDeleteCascadeRegistry
    from tai42_skeleton.tools.delete_referees import ToolDeleteRefereeRegistry
    from tai42_skeleton.tools.detach_referees import StateTemplateDetachRefereeRegistry
    from tai42_skeleton.tools.rename_cascades import ToolRenameCascadeRegistry
    from tai42_skeleton.tools.rename_referees import ToolRenameRefereeRegistry
    from tai42_skeleton.webhooks.registry import WebhookVerifierRegistry


class ServingCoreAccessMixin(LifecycleState):
    """Lifecycle mixin exposing per-epoch serving-core collaborators as forwarding reads."""

    # -- per-epoch serving core (forwarding reads) -----------------------------
    # Every collaborator the lifecycle swaps per epoch is read through the serving
    # generation the reading work belongs to: the build's own work reads the core of the
    # epoch under construction (so ``start()`` and the epoch handlers register into it),
    # every other piece of work the installed epoch's core. A reload that swaps in a fresh
    # epoch is therefore visible at every read site with no rebinding.

    @property
    def _serving_core(self) -> "ServingCore":
        """The serving core of the generation this work belongs to.

        Work marked as a build (:func:`~tai42_skeleton.app.epoch.building`) resolves the core
        of the generation under construction, so ``start()``, the component imports, the epoch
        handlers and the bindings register into it. A task such work starts in a copy of its own
        context keeps the mark and goes on reading that same generation, the live one once it is
        swapped in; one started in a context built without the mark reads as unmarked work. A
        marked read of an epoch with no core — before ``rebuild()`` installed it, or after its
        retire dropped it — is a fault and raises. Every other read — a request on any door, a worker, a hook, a
        scheduler, a channel turn — resolves :attr:`_live_serving_core`.
        """
        building = epoch_being_built()
        if building is None:
            return self._live_serving_core
        if building.core is None:
            raise RuntimeError(
                f"epoch {building.number}, the generation this build work belongs to, has no serving core"
            )
        return building.core

    @property
    def _live_serving_core(self) -> "ServingCore":
        """The LIVE generation's core, or the boot scaffold while no epoch is installed; else a loud error.

        Reads that mean the live generation whoever asks resolve THIS. During a reload a
        live epoch is ALWAYS installed (``current_epoch()`` is the outgoing generation until
        the atomic swap), so such a read never sees the generation under construction — a
        build that then FAILS can never leave a surviving epoch's memoized verifier bound
        onto the discarded generation's provider instances (the zero-mutation invariant).
        An installed epoch without a core is a fault and raises. Before the boot epoch is
        installed, and after the worker lifespan has cleared it, reads resolve the boot
        scaffold, which registration and the pre-boot harness read; no request is served in
        that window.
        """
        epoch = current_epoch_or_none()
        if epoch is not None:
            if epoch.core is None:
                raise RuntimeError("the live epoch has no serving core installed")
            return epoch.core
        if self._scaffold_core is not None:
            return self._scaffold_core
        raise RuntimeError("no serving epoch is installed and no boot scaffold exists")

    # -- recorded auth providers -------------------------------------------------

    def record_auth_provider(self, name: str, provider: IdentityProvider) -> None:
        """Record the identity provider instantiated for ``name`` on the serving core.

        Written to the core under construction by the build's own work (else the live one),
        so a failed build's providers are discarded with its core.
        """
        self._serving_core.active_auth_providers[name] = provider

    def recorded_auth_providers(self) -> Mapping[str, IdentityProvider]:
        """The recorded identity providers by name, read-only, of the generation this work belongs to.

        The build's own work resolves the epoch being built, every other read the live one.
        The view follows later records on the same core.
        """
        return MappingProxyType(self._serving_core.active_auth_providers)

    # Generation state on the epoch's core, reached read/write through these forwarding
    # properties: ``start()`` and the runtime MCP mutators write the epoch under
    # construction in the build's own work and the live epoch's core otherwise, so a
    # failed build never touches the serving generation. ``_manifest is None`` on a
    # fresh core is the pre-boot no-op contract the registration decorators check.

    @property
    def _manifest(self) -> "Manifest | None":
        return self._serving_core._manifest

    @_manifest.setter
    def _manifest(self, value: "Manifest | None") -> None:
        self._serving_core._manifest = value

    @property
    def _tool_registry(self) -> ToolRegistry:
        return self._serving_core._tool_registry

    @_tool_registry.setter
    def _tool_registry(self, value: ToolRegistry) -> None:
        self._serving_core._tool_registry = value

    @property
    def _extension_registry(self) -> ExtensionRegistry:
        return self._serving_core._extension_registry

    @_extension_registry.setter
    def _extension_registry(self, value: ExtensionRegistry) -> None:
        self._serving_core._extension_registry = value

    @property
    def _failed_mcps(self) -> dict[str, dict[str, Any]]:
        return self._serving_core._failed_mcps

    @_failed_mcps.setter
    def _failed_mcps(self, value: dict[str, dict[str, Any]]) -> None:
        self._serving_core._failed_mcps = value

    @property
    def _mcp_bound_tools(self) -> dict[str, set[str]]:
        return self._serving_core._mcp_bound_tools

    @_mcp_bound_tools.setter
    def _mcp_bound_tools(self, value: dict[str, set[str]]) -> None:
        self._serving_core._mcp_bound_tools = value

    @property
    def _mcp_preset_conflicts(self) -> dict[str, set[str]]:
        return self._serving_core._mcp_preset_conflicts

    @_mcp_preset_conflicts.setter
    def _mcp_preset_conflicts(self, value: dict[str, set[str]]) -> None:
        self._serving_core._mcp_preset_conflicts = value

    @property
    def _mcp_credential_demanded(self) -> set[str]:
        return self._serving_core._mcp_credential_demanded

    @_mcp_credential_demanded.setter
    def _mcp_credential_demanded(self, value: set[str]) -> None:
        self._serving_core._mcp_credential_demanded = value

    @property
    def _mcp_listed_tools(self) -> dict[str, list["mcp.types.Tool"]]:
        return self._serving_core._mcp_listed_tools

    @_mcp_listed_tools.setter
    def _mcp_listed_tools(self, value: dict[str, list["mcp.types.Tool"]]) -> None:
        self._serving_core._mcp_listed_tools = value

    @property
    def _mcp_unusable_tools(self) -> dict[str, set[str]]:
        return self._serving_core._mcp_unusable_tools

    @_mcp_unusable_tools.setter
    def _mcp_unusable_tools(self, value: dict[str, set[str]]) -> None:
        self._serving_core._mcp_unusable_tools = value

    @property
    def _resource_manager_cache(self) -> "ResourceManager | None":
        return self._serving_core._resource_manager_cache

    @_resource_manager_cache.setter
    def _resource_manager_cache(self, value: "ResourceManager | None") -> None:
        self._serving_core._resource_manager_cache = value

    @property
    def _fast_mcp(self) -> FastMCP:
        return self._serving_core._fast_mcp

    @property
    def _session_registry(self) -> "SessionRegistry":
        return self._serving_core._session_registry

    @property
    def _tool_binding(self) -> "ToolBinding":
        return self._serving_core._tool_binding

    @property
    def _agent_binding(self) -> "AgentBinding":
        return self._serving_core._agent_binding

    @property
    def _backend_holder(self) -> "BackendHolder":
        return self._serving_core._backend_holder

    @property
    def _sandbox_holder(self) -> "SandboxHolder":
        return self._serving_core._sandbox_holder

    @property
    def _http_surface(self) -> "HttpSurface":
        return self._serving_core._http_surface

    @property
    def _webhook_verifier_registry(self) -> "WebhookVerifierRegistry":
        return self._serving_core._webhook_verifier_registry

    @property
    def _channel_registry(self) -> "ChannelRegistry":
        return self._serving_core._channel_registry

    @property
    def _prefix_mark_registry(self) -> "PrefixMarkRegistry":
        return self._serving_core._prefix_mark_registry

    @property
    def _write_validator_registry(self) -> "PresetWriteValidatorRegistry":
        return self._serving_core._write_validator_registry

    @property
    def _target_validator_registry(self) -> "TargetBindValidatorRegistry":
        return self._serving_core._target_validator_registry

    def target_validator(self, target_kind: str, target_name: str) -> "TargetBindValidator | None":
        """The bind validator the owner of ``(target_kind, target_name)`` registered, or ``None``."""
        return self._serving_core._target_validator_registry.get(target_kind, target_name)

    @property
    def _input_schema_support_registry(self) -> "PresetInputSchemaSupportRegistry":
        return self._serving_core._input_schema_support_registry

    @property
    def _registration_tier_registry(self) -> "ToolTierRegistry":
        return self._serving_core._registration_tier_registry

    @property
    def _tool_refs_registry(self) -> "ToolRefsRegistry":
        return self._serving_core._tool_refs_registry

    @property
    def _template_refs_registry(self) -> "TemplateRefsRegistry":
        return self._serving_core._template_refs_registry

    @property
    def _tool_retry_registry(self) -> "ToolRetryRegistry":
        return self._serving_core._tool_retry_registry

    @property
    def _tool_extras_registry(self) -> "ToolExtrasRegistry":
        return self._serving_core._tool_extras_registry

    @property
    def _tool_pause_registry(self) -> "ToolPauseRegistry":
        return self._serving_core._tool_pause_registry

    @property
    def _rename_referee_registry(self) -> "ToolRenameRefereeRegistry":
        return self._serving_core._rename_referee_registry

    @property
    def _rename_cascade_registry(self) -> "ToolRenameCascadeRegistry":
        return self._serving_core._rename_cascade_registry

    @property
    def _delete_referee_registry(self) -> "ToolDeleteRefereeRegistry":
        return self._serving_core._delete_referee_registry

    @property
    def _delete_cascade_registry(self) -> "ToolDeleteCascadeRegistry":
        return self._serving_core._delete_cascade_registry

    @property
    def _detach_referee_registry(self) -> "StateTemplateDetachRefereeRegistry":
        return self._serving_core._detach_referee_registry

    @property
    def _template_delete_referee_registry(self) -> "TemplateDeleteRefereeRegistry":
        return self._serving_core._template_delete_referee_registry

    @property
    def _jq_library_referee_registry(self) -> "JqLibraryRefereeRegistry":
        return self._serving_core._jq_library_referee_registry

    async def jq_library_referee_reports(self, changes: Mapping[str, str | None]) -> list[str]:
        """Every registered jq library referee's report on the library write naming the files ``changes`` holds."""
        return await self._serving_core._jq_library_referee_registry.reports(changes)

    @property
    def _seed_registry(self) -> "PresetSeedRegistry":
        return self._serving_core._seed_registry

    @property
    def _backup_registry(self) -> "BackupRegistry":
        return self._serving_core._backup_registry

    @property
    def _states_service(self) -> "StatesService":
        return self._serving_core._states_service

    @property
    def _states_attach_validators(self) -> "StatesAttachValidatorRegistry":
        return self._serving_core._states_attach_validators

    @property
    def _states_attach_reconcilers(self) -> "StatesAttachReconcilerRegistry":
        return self._serving_core._states_attach_reconcilers

    @property
    def _states_consumer_listers(self) -> "StatesConsumerListerRegistry":
        return self._serving_core._states_consumer_listers

    @property
    def _states_template_seeds(self) -> "StateTemplateSeedRegistry":
        return self._serving_core._states_template_seeds

    @property
    def _preset_manager(self) -> "PresetManager":
        return self._serving_core._preset_manager
