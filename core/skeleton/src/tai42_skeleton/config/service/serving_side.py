"""The pipeline collaborator of a serving process: the live surface the validation reads through.

:meth:`~tai42_skeleton.config.service.service.ConfigService.from_app` wires it. The served tools and the
extension combo dry run are the app's extensions facet's; the ``api_tools`` curation is checked
against every operation face of the live generation, projected as a tool or not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.connectors.providers.registry import list_connectors
from tai42_skeleton.operations.presets.taken_name import tool_name_holder
from tai42_skeleton.operations.projection import curated_operation, refuse_curation_naming_no_face
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.tools.naming import connector_names

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastmcp.tools.base import Tool
    from tai42_contract.manifest import ApiToolsConfig, ExtensionElement

    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.manifest.curated_operation import CuratedOperation


class ServingSideChecks:
    """The live-surface checks of a serving process, over the running ``app``."""

    def __init__(self, app: TaiMCP) -> None:
        """Check against the live surface of ``app``."""
        self._app = app

    async def served_bases(self) -> dict[str, Tool]:
        """Every tool the live serving generation serves, by name."""
        return await self._app.extensions.served_bases()

    def check_combo(self, tool: str, combo: Sequence[ExtensionElement], *, base: Tool | None) -> None:
        """Dry-run bind one extension combo on ``tool`` over ``base``; raises on a refusal."""
        self._app.extensions.check_combo(tool, combo, base=base)

    def check_curation(self, config: ApiToolsConfig) -> None:
        """Raise ``ValueError`` on an ``api_tools`` name no operation face carries.

        The faces are every operation's of the COMMITTED generation, projected as a tool or not.
        """
        refuse_curation_naming_no_face(config, operation_registry.face_names())

    def curated_operation(self, name: str, config: ApiToolsConfig) -> CuratedOperation | None:
        """What ``config`` makes of the COMMITTED generation's operation ``name``, ``None`` where none has the name."""
        return curated_operation(name, config, operation_registry)

    async def name_holder(self, name: str) -> str | None:
        """Who holds ``name`` as a tool's, a stored preset's or a branch's, or as an installed connector's."""
        return await tool_name_holder(name) or connector_names(list_connectors(), ()).get(name)
