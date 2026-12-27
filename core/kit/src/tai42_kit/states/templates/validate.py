"""The platform state-template document parser and validator.

Parses a raw JSON document into a :class:`~tai42_kit.states.templates.model.StateTemplate`:
the document's shape (every section, the name law, no key outside the platform set) is the
contract's :class:`~tai42_contract.states.models.StateTemplateDocument`; this module adds the
rules that span sections — parameter markers against declared parameters, the
fragment as an object schema, each parameter, declarations and reconcile input schema as a schema
whose references resolve inside it, regime and program paths inside the fragment, program names and
params as jq identifiers, and every inline jq body non-empty. A consumer keeps its own documents
beside the template under its own kind (validated through its registered attach validator).
"""

from __future__ import annotations

import re
from typing import Any

from tai42_contract.states.errors import SchemaValidationError, TemplateValidationError
from tai42_contract.states.models import (
    StateTemplateDeclarations,
    StateTemplateDocument,
    StateTemplateJq,
    StateTemplateParameter,
    StateTemplateReconcile,
)
from tai42_contract.template import TemplatedText

from tai42_kit.states.schema_rules import check_document_rules, validate_schema
from tai42_kit.states.schema_walk import pointer_places
from tai42_kit.states.templates.model import TEMPLATE_KIND, StateTemplate
from tai42_kit.states.templates.parameters import is_marker, iter_marker_names, substitute_parameters
from tai42_kit.states.templates.regimes import validate_regime_path
from tai42_kit.utils.data.jq_worker import is_empty_expression

#: A ``template_jq`` program name: a lowercase identifier — the readable handle an
#: ``input`` program is called by (``<name>(…)``), and a jq-safe function name.
_MEMBER_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _require_type(value: Any, kind: type, *, where: str) -> Any:
    if isinstance(value, bool) or not isinstance(value, kind):
        raise TemplateValidationError(f"{where} must be a {kind.__name__}, got {type(value).__name__}")
    return value


def _check_value_schema(schema: dict[str, Any], *, where: str) -> None:
    """A schema an attach value is validated against holds the record schema's document rules.

    :func:`~tai42_kit.states.schema_rules.check_document_rules`, opened by ``where``: every
    ``$ref`` resolves inside the schema itself, so validating a value never reaches a schema
    outside it.
    """
    try:
        check_document_rules(schema, subject=where)
    except SchemaValidationError as exc:
        raise TemplateValidationError(str(exc)) from exc


def _check_predicate(check: TemplatedText | None, *, where: str) -> None:
    """An optional ``check`` given inline is non-empty."""
    if check is not None and check.content is not None and is_empty_expression(check.content):
        raise TemplateValidationError(f"{where} must be a non-empty jq predicate or omitted")


def _check_declarations(declarations: StateTemplateDeclarations) -> None:
    """The declarations schema is a value schema (:func:`_check_value_schema`); an inline ``check`` is non-empty."""
    _check_value_schema(declarations.schema_, where="declarations schema")
    _check_predicate(declarations.check, where="declarations check")


def _check_identifier_list(values: list[str], *, where: str) -> None:
    """A list of unique identifier strings (a program's ``params``)."""
    seen: set[str] = set()
    for item in values:
        if not _MEMBER_NAME_RE.fullmatch(item):
            raise TemplateValidationError(
                f"{where} entry {item!r} must be an identifier matching {_MEMBER_NAME_RE.pattern}"
            )
        if item in seen:
            raise TemplateValidationError(f"{where} names {item!r} more than once")
        seen.add(item)


def _check_path_list(paths: list[list[str]], *, where: str) -> None:
    """Each template-relative record path is a list of non-empty segments (keys or the ``"*"`` wildcard)."""
    for i, path in enumerate(paths):
        for seg in path:
            if not seg:
                raise TemplateValidationError(f"{where}[{i}] segment {seg!r} must be a non-empty string ('*' or a key)")


def _check_program_body(text: TemplatedText, *, where: str) -> None:
    """An inline program body is non-empty."""
    if text.content is not None and is_empty_expression(text.content):
        raise TemplateValidationError(f"{where} must be a non-empty jq program")


def _check_template_jq(programs: dict[str, StateTemplateJq]) -> None:
    """Each program name and its ``params`` are jq identifiers, each inline body non-empty, each path well formed."""
    for name, program in programs.items():
        where = f"template_jq {name!r}"
        if not _MEMBER_NAME_RE.fullmatch(name):
            raise TemplateValidationError(f"template_jq name {name!r} must match {_MEMBER_NAME_RE.pattern}")
        _check_program_body(program.jq, where=f"{where} jq")
        _check_identifier_list(program.params, where=f"{where} params")
        _check_path_list(program.reads, where=f"{where} reads")
        _check_path_list(program.writes, where=f"{where} writes")


def _check_reconcile(reconcile: StateTemplateReconcile) -> None:
    """Each inline reconcile program is non-empty; the input schema is a value schema (:func:`_check_value_schema`)."""
    _check_program_body(reconcile.orphans, where="reconcile orphans")
    _check_program_body(reconcile.close, where="reconcile close")
    if reconcile.input is not None:
        _check_value_schema(reconcile.input.schema_, where="reconcile input schema")
        _check_predicate(reconcile.input.check, where="reconcile input check")


def _validate_fragment_schema(name: str, fragment: dict[str, Any]) -> None:
    """The fragment, with defaults substituted, must pass the shared object-schema validator.

    Object-rooted, a valid draft 2020-12 schema. What a parameter without a default is to supply
    is left out of it; the attach, which holds the value, checks the whole.
    """
    try:
        validate_schema(_settled(fragment, fragment))
    except SchemaValidationError as exc:
        raise TemplateValidationError(f"template {name!r} schema fragment is not a valid object schema: {exc}") from exc


_LEFT_OUT: Any = object()
# The keywords holding a list of schemas, whose places a pointer may count.
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})


def _settled(node: Any, fragment: dict[str, Any], keyword: str = "") -> Any:
    """A copy of ``node``, the value of ``keyword`` in ``fragment``, without what a standing marker is to supply.

    A keyword, key or list entry that is a marker is left out, with a list this leaves empty and a
    ``$ref`` that leads into a marker; a marker in a list of schemas is a schema that asks nothing.
    """
    if is_marker(node):
        return _LEFT_OUT
    if isinstance(node, dict):
        settled = {key: _settled(value, fragment, key) for key, value in node.items()}
        if isinstance(node.get("$ref"), str) and _leads_into_marker(fragment, node["$ref"]):
            del settled["$ref"]
        return {key: value for key, value in settled.items() if value is not _LEFT_OUT}
    if isinstance(node, list):
        if keyword in _SCHEMA_LISTS:
            return [{} if is_marker(value) else _settled(value, fragment) for value in node]
        kept = [item for value in node if (item := _settled(value, fragment)) is not _LEFT_OUT]
        return kept if kept or not node else _LEFT_OUT
    return node


def _leads_into_marker(fragment: dict[str, Any], reference: str) -> bool:
    if not reference.startswith("#/"):
        return False
    try:
        return is_marker(pointer_places(fragment, reference, ends_at=is_marker)[-1])
    except SchemaValidationError:
        return False


def _defaults_fragment(
    name: str, schema: dict[str, Any], parameters: dict[str, StateTemplateParameter]
) -> dict[str, Any]:
    """The fragment with parameter defaults substituted, after the marker/parameter cross-check.

    Every marker names a declared parameter, a no-default parameter appears as a marker, and the
    substituted fragment is a valid object schema. A marker without a default stands in the answer.
    """
    marker_names = set(iter_marker_names(schema))
    unknown = sorted(marker_names - set(parameters))
    if unknown:
        raise TemplateValidationError(f"schema references undeclared parameter(s) {unknown}")
    for pname, param in parameters.items():
        if not param.has_default and pname not in marker_names:
            raise TemplateValidationError(
                f"parameter {pname!r} has no default, so it must appear as a $parameter marker in the fragment"
            )
    fragment = substitute_parameters(schema, {n: p.default for n, p in parameters.items() if p.has_default})
    _validate_fragment_schema(name, fragment)
    return fragment


def _check_program_paths(programs: dict[str, StateTemplateJq], fragment: dict[str, Any]) -> None:
    """Every update program's ``reads``/``writes`` path lies inside the fragment."""
    for program_name, program in programs.items():
        for path in (*program.reads, *program.writes):
            try:
                validate_regime_path(fragment, path)
            except TemplateValidationError as exc:
                raise TemplateValidationError(f"template_jq {program_name!r}: {exc}") from exc


def validate_template_document(doc: Any) -> StateTemplateDocument:
    """The checks of a state-template document that read the document alone, whatever its fragment.

    The document must carry ``kind == "state-template"``; each parameter, declarations
    and reconcile input schema is a valid value schema, program names and params are jq identifiers, and every inline
    jq body is non-empty. No body is rendered or compiled here:
    :func:`~tai42_kit.states.templates.programs.compile_programs` does both. Raises on the first
    violation: pydantic's ``ValidationError`` where the document does not parse as a
    :class:`~tai42_contract.states.models.StateTemplateDocument`,
    :class:`~tai42_contract.states.errors.TemplateValidationError` on every other rule.
    """
    _require_type(doc, dict, where="template document")
    if doc.get("kind") != TEMPLATE_KIND:
        raise TemplateValidationError(f"template kind must be {TEMPLATE_KIND!r}, got {doc.get('kind')!r}")
    typed = StateTemplateDocument.model_validate(doc)
    for pname, param in typed.parameters.items():
        _check_value_schema(param.schema_, where=f"parameter {pname!r} schema")
    if typed.declarations is not None:
        _check_declarations(typed.declarations)
    _check_template_jq(dict(typed.template_jq or {}))
    if typed.reconcile is not None:
        _check_reconcile(typed.reconcile)
    return typed


def validate_template_fragment(typed: StateTemplateDocument, schema: dict[str, Any]) -> dict[str, Any]:
    """The checks of a template's dict fragment ``schema``; answers the defaults-substituted fragment.

    A no-default parameter must appear as a marker and every marker names a declared parameter,
    the defaults-substituted fragment passes ``validate_schema``, and regime and update-program
    paths lie inside it (``"*"`` only over ``items``/``additionalProperties``).
    """
    defaults_fragment = _defaults_fragment(typed.name, schema, typed.parameters)
    for rule in typed.regimes:
        validate_regime_path(defaults_fragment, list(rule.path))
    _check_program_paths(dict(typed.template_jq or {}), defaults_fragment)
    return defaults_fragment


def validate_template(doc: Any) -> StateTemplate:
    """Parse and validate a raw platform state-template document into a :class:`StateTemplate`.

    The document must carry a dict fragment ``schema`` (a by-id fragment is resolved by the
    caller first); then :func:`validate_template_document` and :func:`validate_template_fragment`.
    Raises on the first violation: pydantic's ``ValidationError`` where the document does not parse
    as a :class:`~tai42_contract.states.models.StateTemplateDocument`,
    :class:`~tai42_contract.states.errors.TemplateValidationError` on every other rule.
    """
    _require_type(doc, dict, where="template document")
    schema = _require_type(doc.get("schema"), dict, where="schema")
    typed = validate_template_document(doc)
    validate_template_fragment(typed, schema)
    template_jq = dict(typed.template_jq or {})
    return StateTemplate(
        name=typed.name,
        description=typed.description,
        parameters=dict(typed.parameters),
        schema=schema,
        regimes=list(typed.regimes),
        reads=typed.reads,
        declarations=typed.declarations,
        trace=typed.trace,
        template_jq=template_jq,
        reconcile=typed.reconcile,
    )
