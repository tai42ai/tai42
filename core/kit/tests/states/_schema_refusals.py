"""The JSON Schema meta-schema identifiers and the refusal texts the schema-rule tests match."""

from __future__ import annotations

M20 = "https://json-schema.org/draft/2020-12/schema"
APPLICATOR = "https://json-schema.org/draft/2020-12/meta/applicator"
CORE = "https://json-schema.org/draft/2020-12/meta/core"


def not_an_index(ref: str, segment: str) -> str:
    """The refusal of ``ref`` indexing an array with ``segment``, which is no JSON Pointer array index."""
    return (
        f"$ref {ref!r} indexes an array with {segment!r}, which is not a JSON Pointer array index: "
        "write the index as a whole number like 0 or 2"
    )


def meta_schema_id_taken(uri: str) -> str:
    """The refusal of a root ``$id`` that names the meta-schema ``uri``."""
    return (
        f"state schema breaks the JSON Schema rules at $id: $id {uri!r} names a JSON Schema meta-schema: a schema "
        "cannot take a meta-schema's identifier — give it an identifier of its own, or drop the $id"
    )
