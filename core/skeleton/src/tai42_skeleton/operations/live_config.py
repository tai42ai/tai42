"""The live configuration, read for the holder check of an operation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from tai42_contract.manifest import ExtensionElement

from tai42_skeleton.app import instance
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.manifest import union_tool_extensions
from tai42_skeleton.operations import reference_graph
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.reference_graph import StoredPresets


async def live_judged_config(
    op_name: str, mounted_extensions: Mapping[str, Sequence[Sequence[ExtensionElement]]] | None = None
) -> JudgedConfig:
    """The stored presets, the deployment's settings judged for ``op_name`` and the live manifest's map.

    An unpick starts from that map and ``mounted_extensions``, the combos by served name that the stored
    settings of the mounted server it is of hold.
    """
    presets = await StoredPresets.read()
    env = await ConfigService.from_app().read_deployment_settings(op_name)
    walked = await reference_graph.deployment_settings_references(env)
    extensions = instance.app.admin.live_manifest_typed.tool_extensions
    return JudgedConfig._over(
        presets, walked, extensions, union_tool_extensions([extensions, mounted_extensions or {}], {})
    )
