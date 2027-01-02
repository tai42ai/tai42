"""The ``app.tools`` facade."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.retry import RetryLevel
from tai42_contract.tools import TOOLS_REFEREE_KIND

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Any

    from fastmcp.tools import Tool
    from tai42_contract.app.facets.routing import RouteAction
    from tai42_contract.manifest import ExtensionElement
    from tai42_contract.tools import (
        ClientTool,
        StateTemplateDetachReferee,
        TemplateRef,
        TemplateRefsExtractor,
        ToolDeleteCascade,
        ToolDeleteReferee,
        ToolRefsExtractor,
        ToolRenameCascade,
        ToolRenameReferee,
        ToolRunKind,
    )


class ToolsFacet(_Facet):
    """``app.tools`` — tool/toolkit registration + lookup (``AppTools``)."""

    def tool(self, *args, force: bool = False, **kwargs) -> Callable[..., Any]:
        """Register a tool via decorator; ``force`` registers it even where the manifest does not include it.

        A name already registered raises :class:`~tai42_contract.tools.ToolAlreadyRegisteredError`, ``force`` or not.
        """
        return self._app._tool_binding.tool(*args, force=force, **kwargs)

    def toolkit(self, *args, **kwargs):
        """Register a toolkit (a group of related tools registered together)."""
        return self._app._tool_binding.toolkit(*args, **kwargs)

    def tool_title(self, func) -> str:
        """The display title derived for the tool function ``func``."""
        return self._app._tool_binding.tool_title(func)

    async def get_tool(self, key: str) -> Tool:
        """The registered :class:`Tool` for ``key``."""
        return await self._app._tool_binding.get_tool(key)

    async def has_tool(self, key: str) -> bool:
        """Whether a tool is registered under ``key``, by a lookup of that one name."""
        return await self._app._tool_binding.has_tool(key)

    async def get_tools(self) -> dict[str, Tool]:
        """Every registered tool keyed by name."""
        return await self._app._tool_binding.get_tools()

    async def get_client_tools(
        self, names: list[str] | None = None, *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> list[ClientTool]:
        """The handles of the tools named in ``names`` (all when ``None``), each call of one dispatched at ``retry``."""
        return await self._app._tool_binding.get_client_tools(names, retry=retry)

    async def run_tool(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool = False,
        continues_chain: Sequence[str] | None = None,
        extras: Mapping[str, Any] | None = None,
        raise_failed_result: bool = False,
        retry: RetryLevel = RetryLevel.NEVER_REACHED,
    ) -> Any:
        """Execute the tool ``key`` with ``arguments``; ``offload_sync`` runs a sync tool off the event loop.

        ``continues_chain`` is the in-process seam keyword the platform's continuation runners pass
        on the one dispatch that re-enters a parked run: it SETS the restored call chain rather than
        pushing ``key``, so the continuation tool's own name is not re-added.

        ``extras`` is the in-process seam keyword a door passes when it STARTS a run: the mapping is
        set on the dispatch's call frame so the started tool reads it through :meth:`extras`, and
        every nested dispatch reads an empty mapping.

        ``raise_failed_result`` raises a failed call's result as the failure it stands for.

        ``retry`` says after which failures the call is made once more.
        """
        return await self._app._tool_binding.run_tool(
            key,
            arguments,
            offload_sync=offload_sync,
            continues_chain=continues_chain,
            extras=extras,
            raise_failed_result=raise_failed_result,
            retry=retry,
        )

    def checked_return(self, name: str, returned: Any, check: Callable[[Any], None]) -> Any:
        """``returned``, what the wrapped tool ``name`` returned, as an extension hands it on once ``check`` read it."""
        from tai42_skeleton.tools.binding.in_process_run import checked_return

        return checked_return(name, returned, check)

    def extras(self) -> Mapping[str, Any]:
        """The ambient door ``extras`` the current run was started with (empty when none)."""
        from tai42_contract.tools import current_extras

        return current_extras()

    async def declared_extras(self, name: str) -> frozenset[str]:
        """The door ``extras`` keys tool ``name`` declares reading (a preset inherits its base tool's)."""
        return await self._app._tool_binding.declared_extras(name)

    async def pauses(self, key: str) -> bool:
        """Whether a dispatch of ``key`` can return a park signal (a declared tool, its presets and branches)."""
        return await self._app._tool_binding.pauses(key)

    async def run_kind(self, key: str) -> ToolRunKind:
        """The run kind an outermost dispatch of ``key`` starts (its own or its base tool's declaration)."""
        return await self._app._tool_binding.run_kind(key)

    def remove_tool(self, name: str) -> None:
        """Unregister the tool named ``name``."""
        return self._app._tool_binding.remove_tool(name)

    def surface_generation(self) -> int:
        """A number that changes whenever the set of tools this process lists changes."""
        from tai42_skeleton.tools.binding.surface import tool_surface_generation

        return tool_surface_generation()

    def register_tool_info(self, name: str, combos: Sequence[Sequence[ExtensionElement]] | None = None):
        """Record extension-combo metadata for the base tool ``name``."""
        return self._app._tool_binding.register_tool_info(name, combos)

    def unregister_tool_info(self, name: str):
        """Drop the extension-combo metadata recorded for ``name``."""
        return self._app._tool_binding.unregister_tool_info(name)

    def unregister_tool_base(self, tool_name: str) -> list[str]:
        """Unregister the base tool ``tool_name`` and return the names removed with it."""
        return self._app._tool_binding.unregister_tool_base(tool_name)

    def tool_refs_extractor(self, name: str) -> ToolRefsExtractor | None:
        """The tool-references extractor the base tool ``name`` declared, or ``None`` when it declared none."""
        return self._app._tool_binding.tool_refs_extractor(name)

    def template_refs_extractor(self, name: str) -> TemplateRefsExtractor | None:
        """The template-references extractor the base tool ``name`` declared, or ``None`` when it declared none."""
        return self._app._tool_binding.template_refs_extractor(name)

    async def kwargs_template_refs(self, tool: str, kwargs: Mapping[str, Any]) -> list[TemplateRef]:
        """The stored template ids a call of ``tool`` with ``kwargs`` names, by the platform's one reference walk."""
        from tai42_skeleton.operations.reference_graph import kwargs_template_refs

        return await kwargs_template_refs(tool, kwargs)

    def base_of(self, name: str) -> str:
        """The base tool ``name`` was produced from: ``name`` for a base/unbound name, the origin base for a branch."""
        return self._app._tool_binding.base_of(name)

    def tools_beneath(self, name: str) -> list[str]:
        """The tools the extension branch ``name`` stands on: its base, then each layer beneath it, or none."""
        return self._app._tool_binding.tools_beneath(name)

    def branches_of(self, base: str) -> list[str]:
        """The extension branch tools bound off the base tool ``base``, in registration order (empty when none)."""
        return self._app._tool_binding.branches_of(base)

    def is_branch(self, name: str) -> bool:
        """Whether ``name`` is an extension branch tool rather than a base."""
        return self._app._tool_binding.is_branch(name)

    def mcp_bound_names(self, title: str) -> frozenset[str]:
        """A read-only snapshot of the tool names the MCP server ``title`` binds (empty for an unknown title)."""
        return self._app._tool_binding.mcp_bound_names(title)

    def register_rename_referee(self, provider: ToolRenameReferee) -> None:
        """Register a rename referee that vets a tool rename before it commits."""
        return self._app._rename_referee_registry.register(provider)

    def rename_referees(self) -> list[ToolRenameReferee]:
        """Every registered rename referee (plugin providers + platform-internal wiring).

        Skeleton-only — the rename gate and the referees preview door consult it, so it is not on
        the ``AppTools`` protocol (the register-only seam), the same precedent
        :meth:`PresetsFacet.write_validator` sets.
        """
        return self._app._rename_referee_registry.all()

    def register_rename_cascade(self, provider: ToolRenameCascade) -> None:
        """Register a rename cascade the preset rename runs once it proceeds."""
        return self._app._rename_cascade_registry.register(provider)

    def rename_cascades(self) -> list[ToolRenameCascade]:
        """Every registered rename cascade, in registration order."""
        return self._app._rename_cascade_registry.all()

    def register_delete_referee(self, provider: ToolDeleteReferee, kind: str = TOOLS_REFEREE_KIND) -> None:
        """Register a delete referee: it answers who uses the things of ``kind`` a delete removes."""
        return self._app._delete_referee_registry.register(provider, kind)

    def delete_referees(self, kind: str = TOOLS_REFEREE_KIND) -> list[ToolDeleteReferee]:
        """Every delete referee registered for ``kind`` (plugin providers + platform-internal wiring).

        Skeleton-only — not on the ``AppTools`` protocol's read side (the register-only seam),
        mirroring :meth:`rename_referees`.
        """
        return self._app._delete_referee_registry.of_kind(kind)

    def register_delete_cascade(self, provider: ToolDeleteCascade) -> None:
        """Register a delete cascade the preset delete runs once it proceeds."""
        return self._app._delete_cascade_registry.register(provider)

    def delete_cascades(self) -> list[ToolDeleteCascade]:
        """Every registered delete cascade, in registration order."""
        return self._app._delete_cascade_registry.all()

    def register_detach_referee(self, provider: StateTemplateDetachReferee) -> None:
        """Register a state-template detach referee that vets a detach before it commits."""
        return self._app._detach_referee_registry.register(provider)

    def detach_referees(self) -> list[StateTemplateDetachReferee]:
        """Every registered state-template detach referee (platform-internal binding holders + plugin providers).

        Skeleton-only — the state-template detach door consults it, so it is not on the
        ``AppTools`` protocol's read side (the register-only seam), mirroring
        :meth:`delete_referees`.
        """
        return self._app._detach_referee_registry.all()

    def register_tier(self, base_tool: str, tier: RouteAction) -> None:
        """Bind the registration ``tier`` (route action) for ``base_tool``."""
        return self._app._registration_tier_registry.register(base_tool, tier)

    def tier(self, base_tool: str) -> RouteAction | None:
        """The registration tier bound for ``base_tool``, or ``None`` when none is bound."""
        return self._app._registration_tier_registry.get(base_tool)
