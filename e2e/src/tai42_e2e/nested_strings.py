"""The strings a nested JSON value carries."""

from __future__ import annotations


def string_leaves(node: object) -> list[str]:
    """Every string scalar leaf of ``node``, descending maps and lists."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [leaf for value in node.values() for leaf in string_leaves(value)]
    if isinstance(node, list):
        return [leaf for value in node for leaf in string_leaves(value)]
    return []


__all__ = ["string_leaves"]
