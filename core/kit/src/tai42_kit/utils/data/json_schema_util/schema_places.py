"""The places of a schema: where a node keeps its child schemas, and which place a ``$ref`` names."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

#: Keywords under which a schema keeps the parts it refers to.
_DEFINITIONS = ("$defs", "definitions")
#: Keywords whose value is itself a single schema node to recurse into.
_SCHEMA_VALUED = ("items", "contains", "propertyNames", "additionalProperties")
#: Keywords whose value is a mapping of names to schema nodes.
_SCHEMA_MAP_VALUED = ("properties", "patternProperties", *_DEFINITIONS)
#: Keywords whose value is a list of schema nodes; ``items`` is one in the older dialects.
_SCHEMA_LIST_VALUED = ("prefixItems", "items")


def _child_schemas(node: dict[str, Any], path: str) -> Iterator[tuple[Any, str]]:
    """Every child schema node of ``node`` with its JSON path, in document order."""
    for keyword in _SCHEMA_MAP_VALUED:
        mapping = node.get(keyword)
        if isinstance(mapping, dict):
            for name, sub in mapping.items():
                yield sub, f"{path}.{keyword}.{name}"
    for keyword in (*_SCHEMA_LIST_VALUED, "anyOf", "oneOf", "allOf"):
        members = node.get(keyword)
        if isinstance(members, list):
            for index, sub in enumerate(members):
                yield sub, f"{path}.{keyword}[{index}]"
    for keyword in _SCHEMA_VALUED:
        sub = node.get(keyword)
        if isinstance(sub, dict):
            yield sub, f"{path}.{keyword}"


def iter_schema_nodes(schema: Any, path: str = "$") -> Iterator[tuple[dict[str, Any], str]]:
    """Yield every schema node (each ``dict``) in ``schema`` with its JSON path, document order.

    Walks the standard schema-valued positions — ``properties``, ``patternProperties``,
    ``$defs``, ``definitions``, ``prefixItems``, ``anyOf``/``oneOf``/``allOf``, ``items``, ``contains``,
    ``propertyNames`` and ``additionalProperties`` (when a schema node) — without following
    ``$ref`` (a reference target is reached through its own definition), so a reference cycle
    never loops the walk. A non-dict value yields nothing.
    """
    if not isinstance(schema, dict):
        return
    yield schema, path
    for sub, sub_path in _child_schemas(schema, path):
        yield from iter_schema_nodes(sub, sub_path)


def _resolve_local_ref(root: dict[str, Any], ref: str) -> tuple[Any, str] | None:
    """Resolve a local ``$ref`` (``#/...``) against ``root`` to its ``(node, JSON path)``, or ``None``.

    Follows the JSON-pointer tokens (percent-decoded, unescaping ``~1``/``~0``) through object keys and array
    indices. A pointer that does not resolve to a present node returns ``None``.
    """
    if not ref.startswith("#"):
        return None
    pointer = unquote(ref[1:]).lstrip("/")
    if pointer == "":
        return root, "$"
    node: Any = root
    doc_path = "$"
    for raw_token in pointer.split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
            doc_path = f"{doc_path}.{token}"
        elif isinstance(node, list):
            try:
                index = int(token)
            except ValueError:
                return None
            if not 0 <= index < len(node):
                return None
            node = node[index]
            doc_path = f"{doc_path}[{index}]"
        else:
            return None
    return node, doc_path


def referenced_place(root: dict[str, Any], ref: str) -> Any:
    """The schema of ``root`` a ``$ref`` names, or ``None`` when it names none.

    The place its pointer leads to; failing that, a definition of its last segment's name kept
    anywhere in ``root`` (a definition nested in a part is commonly referred to as if it stood
    at the root); failing that, ``root`` itself where that segment is its title.
    """
    resolved = _resolve_local_ref(root, ref)
    if resolved is not None and isinstance(resolved[0], (dict, bool)):
        return resolved[0]
    name = ref.split("/")[-1]
    for node, _ in iter_schema_nodes(root):
        for keyword in _DEFINITIONS:
            definitions = node.get(keyword)
            if isinstance(definitions, dict) and name in definitions:
                return definitions[name]
    return root if name == root.get("title") else None


def _followed(root: dict[str, Any], schema: Any) -> Any:
    """``schema``, or the schema at the end of its chain of ``$ref``; ``None`` for a chain that names none."""
    seen: set[str] = set()
    while isinstance(schema, dict) and "$ref" in schema:
        if schema["$ref"] in seen:
            return None
        seen.add(schema["$ref"])
        schema = referenced_place(root, schema["$ref"])
    return schema
