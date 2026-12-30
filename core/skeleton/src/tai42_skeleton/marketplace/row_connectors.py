"""A ``tools`` row of an item that declares a connector names it; read against the installed items' specs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.plugins import KIND_MANIFEST_BINDINGS

from tai42_skeleton.manifest import nearest_parent_package
from tai42_skeleton.marketplace.provides import declared_connector_id

if TYPE_CHECKING:
    from collections.abc import Iterable

    from tai42_contract.plugins import PluginItem, PluginSpec

    from tai42_skeleton.manifest import Manifest


def refuse_tools_rows_missing_their_connector(manifest: Manifest, specs: Iterable[PluginSpec]) -> None:
    """Raise ``ValueError`` naming every ``tools`` row with no ``connector`` whose item declares one.

    A row is an item's where a call of one of the item's tools can resolve to it: the nearest
    ``tools`` row at or above the item's module, or a row whose module lies under the item's. It is named
    by its place alone: an ``!ENV`` marker may have given its title or its module.
    """
    tool_items: list[tuple[str, PluginItem]] = []
    for spec in specs:
        for item in spec.provides:
            binding = KIND_MANIFEST_BINDINGS.get(item.kind)
            if binding is not None and binding.field == "tools" and item.module is not None:
                tool_items.append((item.module, item))
    rows = manifest.tools_map
    refused: list[str] = []
    for module, row in rows.items():
        if row.connector is not None:
            continue
        declaring: dict[str, list[str]] = {}
        for item_module, item in tool_items:
            connector = declared_connector_id(item)
            if connector is None:
                continue
            if nearest_parent_package(item_module, rows) == module or module.startswith(f"{item_module}."):
                declaring.setdefault(connector, []).append(item.name)
        place = f"tools.{manifest.tools.index(row)}"
        refused.extend(_refused_row(place, names, connector) for connector, names in declaring.items())
    if refused:
        raise ValueError(f"manifest: {'; '.join(refused)}")


def _refused_row(place: str, names: list[str], connector: str) -> str:
    if len(names) == 1:
        return (
            f"{place} names no connector; "
            f"its item {names[0]} declares connector {connector}: set connector: {connector}"
        )
    return (
        f"{place} names no connector; "
        f"its items {', '.join(names)} declare connector {connector}: set connector: {connector}"
    )
