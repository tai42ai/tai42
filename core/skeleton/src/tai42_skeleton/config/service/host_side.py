"""The pipeline collaborators of a host-side process: a process with no serving surface.

A command that runs on the deployment host with no server (``tai marketplace uninstall --offline``)
writes the manifest through the same :class:`~tai42_skeleton.config.service.service.ConfigService` write
stage a server runs, wired by :meth:`~tai42_skeleton.config.service.service.ConfigService.host_side`. It has
no generation to build and nothing to reload, no tool served, no extension registered and no operation surface, so its
admin and its live-surface checks say so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from tai42_skeleton.config.service.results import _LiveSurfaceChecks, _ReloadAdmin
from tai42_skeleton.manifest.curated_operation import CuratedOperation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from fastmcp.tools.base import Tool
    from tai42_contract.manifest import ApiToolsConfig, ExtensionElement, TaiMCPConfig

    from tai42_skeleton.config.deployment_env import DeploymentOwnership
    from tai42_skeleton.manifest import Manifest


class HostSideAdmin(_ReloadAdmin):
    """The reload seam of a host-side process.

    It has no generation to build, so a write is stored unproven and the deployment's next start
    judges it. It serves nothing: the other two methods are not reached by a manifest write that only
    removes entries, and a call is a wiring error and raises.
    """

    @override
    async def reload_from(
        self,
        env: Mapping[str, str],
        read_manifest: Callable[[], Manifest],
        *,
        ownership: DeploymentOwnership,
        persist: Callable[[], object] | None = None,
        settled: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Store the write and build nothing: the deployment loads the written config at its next start."""
        if persist is not None:
            persist()
        if settled is not None:
            await settled()

    @override
    async def reload_config(self) -> dict[str, Any]:
        """Refuse: a host-side process has nothing to reload."""
        raise RuntimeError(
            "a host-side process serves nothing to reload; the deployment loads the written manifest at its next start"
        )

    @override
    async def served_mcp_names(self, config: TaiMCPConfig) -> list[str]:
        """Refuse: a host-side process serves no MCP server to list."""
        raise RuntimeError(
            "a host-side process cannot list the MCP servers a running server serves; "
            "run this change against the running server"
        )


class HostSideChecks(_LiveSurfaceChecks):
    """The live-surface checks of a host-side process.

    It serves no tool, registers no extension and serves no operation surface, so it has no base
    to hand a check, and every combo, extended tool and the ``api_tools`` curation are left to the
    deployment's next start.
    """

    @override
    async def served_bases(self) -> dict[str, Tool]:
        """No tool: a host-side process serves nothing."""
        return {}

    @override
    def check_combo(self, tool: str, combo: Sequence[ExtensionElement], *, base: Tool | None) -> None:
        """Leave every combo to the bind at the deployment's next start.

        A host-side process registers no extension, so every combo is the case the live check
        leaves to the bind after the reload: a combo naming an unregistered extension.
        """

    @override
    def check_curation(self, config: ApiToolsConfig) -> None:
        """Leave the ``api_tools`` curation to the deployment's next start.

        A host-side process registers no operation, so it holds no face to check a curated name
        against; the projection at the next start checks it.
        """

    @override
    def curated_operation(self, name: str, config: ApiToolsConfig) -> CuratedOperation:
        """An operation ``config`` lets be a tool, for any ``name``: an extended tool is left to the next start.

        A host-side process registers no operation, so it cannot tell a name that is none.
        """
        return CuratedOperation()

    @override
    async def name_holder(self, name: str) -> str | None:
        """Refuse: a host-side process binds no tool to ask for a name; a write that adds no title asks none."""
        raise RuntimeError(
            "a host-side process cannot list the names a running server serves; "
            "run this change against the running server"
        )
