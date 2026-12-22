"""One key, one home: a value is a field of the item's connector or a setting, never both.

A setting's home is an ``!ENV`` marker in the item's server declarations; an account's
value's home is a field of one of the ways of the connector the item ships. The rule
reads the declaration and never the value.
"""

from __future__ import annotations

from tai42_contract.plugins import PluginItem, PluginSpec

from tai42_kit.plugins.env_requirements import item_marker_refs


def value_home_refusal(item: PluginItem) -> str | None:
    """The refusal of an item declaring one key both as a connector field and as a setting; ``None`` if none does."""
    if item.connector is None:
        return None
    marker_vars = {ref.var for ref in item_marker_refs(item)}
    for way in item.connector.ways:
        for field in way.credential.fields:
            if field.key in marker_vars:
                return (
                    f"plugin item {item.name}: {field.key} is both a connector field and a setting; "
                    "a value has one home"
                )
    return None


def value_home_refusals(spec: PluginSpec) -> list[str]:
    """Every item's :func:`value_home_refusal` of ``spec``, in ``provides`` order."""
    return [refusal for item in spec.provides if (refusal := value_home_refusal(item)) is not None]


__all__ = ["value_home_refusal", "value_home_refusals"]
