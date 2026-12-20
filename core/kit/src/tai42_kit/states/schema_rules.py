"""The rules a state's JSON-Schema document holds on top of the kit's JSON Schema rules.

An object-rooted schema check (:func:`validate_schema`) and the document rules every schema a
record or a value is validated against holds (:func:`check_document_rules`): one draft 2020-12
dialect, no dynamic references, over the kit's generic rules
(:func:`~tai42_kit.utils.data.json_schema_util.check_schema_rules`).
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator
from tai42_contract.states.errors import SchemaValidationError

from tai42_kit.utils.data.json_schema_util import evaluated_subschemas


def validate_schema(schema: Any) -> None:
    """Accept any valid, object-rooted JSON Schema (draft 2020-12).

    Refuse everything else loudly. Nesting to any depth is the point — the record
    document is validated WHOLE against this schema on every write.
    """
    if not isinstance(schema, dict):
        raise SchemaValidationError("schema must be a JSON object")
    if schema.get("type") != "object":
        raise SchemaValidationError('schema must declare "type": "object"')
    check_document_rules(schema, subject="state schema")


# The draft 2020-12 metaschema URI, as a ``$schema`` value may spell it: any other ``$schema``
# makes jsonschema switch dialect for that node, whose keyword positions the rules do not model.
DRAFT_2020_12 = frozenset(
    {"https://json-schema.org/draft/2020-12/schema", "https://json-schema.org/draft/2020-12/schema#"}
)


def check_document_rules(schema: Any, *, subject: str) -> None:
    """Refuse a schema a draft 2020-12 validator could not check a document against, naming the fault.

    The JSON Schema rules are the kit's
    (:func:`~tai42_kit.utils.data.json_schema_util.check_schema_rules` with
    :class:`~jsonschema.Draft202012Validator`): the meta-schema, compiling ``pattern`` and
    ``patternProperties`` regexes, finite numbers, one resource (no root ``$id`` naming a
    meta-schema, no ``$id`` below the root, unique anchor names, and, under a root ``$id``, no
    ``$dynamicAnchor`` below the root whose name the meta-schema subschema a reference reaches binds
    dynamically or the reference names), every reference
    resolving inside the schema or into a meta-schema (none is fetched), every pointer indexing an
    array with an RFC 6901 index, and no cycle of references that never descends into the
    document. On top of them, a
    states document is one draft 2020-12 dialect without dynamic references: a ``$schema`` naming
    another dialect, or a ``$dynamicRef``, anywhere among the subschemas validation evaluates
    (:func:`~tai42_kit.utils.data.json_schema_util.evaluated_subschemas`: under every applicator
    and at every reference target, whatever form the reference takes) is refused. ``subject``
    opens the message (``"state schema"``, a template's value-schema place). Every refusal raises
    :class:`~tai42_contract.states.errors.SchemaValidationError`.
    """
    try:
        nodes = evaluated_subschemas(schema, Draft202012Validator, subject=subject)
    except ValueError as exc:
        raise SchemaValidationError(str(exc)) from exc
    if any("$dynamicRef" in node for node in nodes):
        raise SchemaValidationError(f"{subject}: $dynamicRef is not supported — use $ref with root-level $defs")
    for node in nodes:
        dialect = node.get("$schema")
        if dialect is not None and dialect not in DRAFT_2020_12:
            raise SchemaValidationError(
                f"{subject}: $schema {dialect!r} is not supported — the schema is one draft 2020-12 document"
            )


__all__ = ["DRAFT_2020_12", "check_document_rules", "validate_schema"]
