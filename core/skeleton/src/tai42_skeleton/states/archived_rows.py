"""The ``states`` section's configuration rows as an archive holds them, each read from its entry.

A template's entry is its document with its record's ``id``, its jq file's text as typed (``jq_source``) and its
``ownership``; a declaration's its document with its composed ``effective_schema`` and its ``ownership``; an
attachment's the values it stores, among them the ``template_id`` of the record it was made to. A reader refuses an
entry of another shape with ``TypeError`` or ``ValueError``, quoting no value.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from tai42_contract.states.models import StateDeclaration, StateTemplateDocument
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_kit.model_refusals import refusals_text
from tai42_kit.states.templates.attach_rules import effective_parameters, validate_attach_path

from tai42_skeleton.states.service.functions import AttachedPrograms, StoredAttachedPrograms, input_programs

__all__ = ["AttachmentRow", "DeclarationRow", "TemplateRow", "attachment_row", "declaration_row", "template_row"]


@dataclass(frozen=True)
class TemplateRow:
    """One template: its record's id, document, stored body, programs' rendered texts, jq text and owner."""

    id: str
    doc: StateTemplateDocument
    body: dict[str, Any]
    programs: dict[str, str]
    jq_source: str | None
    ownership: StateTemplateOwnership

    @classmethod
    def stored(cls, row: Mapping[str, Any]) -> TemplateRow:
        """The template the store's ``row`` holds."""
        body = row["body"]
        return cls(
            row["id"],
            StateTemplateDocument.model_validate(body),
            body,
            row["programs"],
            row["jq_source"],
            row["ownership"],
        )


@dataclass(frozen=True)
class DeclarationRow:
    """One declaration: its document, its composed effective schema and its owner."""

    doc: StateDeclaration
    effective: dict[str, Any]
    ownership: StateOwnership


@dataclass(frozen=True)
class AttachmentRow:
    """One attachment's values, ``parameters`` those its author gave."""

    state: str
    template: str
    template_id: str
    path: list[str]
    parameters: dict[str, Any]
    declarations: dict[str, Any]

    def programs(self, template: TemplateRow, state_ownership: StateOwnership) -> StoredAttachedPrograms:
        """The programs of ``template`` this attachment puts in the jq library, on a state of ``state_ownership``."""
        return StoredAttachedPrograms(
            AttachedPrograms(
                state=self.state,
                template=self.template,
                path=tuple(self.path),
                parameters=effective_parameters(template.doc, self.parameters),
                declarations=self.declarations,
                programs=input_programs(template.body.get("template_jq"), template.programs),
                owner=template.ownership.owner,
            ),
            state_ownership,
        )


def template_row(payload: Mapping[str, Any], entry: object) -> TemplateRow:
    """The template ``entry`` of ``payload`` holds, with the rendered texts ``payload`` holds of its programs."""
    fields = _fields(entry, "template")
    ownership, jq_source = fields.pop("ownership", None), fields.pop("jq_source", None)
    record_id = _record_id(fields.pop("id", None), "id")
    doc = _validated(StateTemplateDocument, fields)
    if jq_source is not None and not isinstance(jq_source, str):
        raise TypeError(f"jq_source must be a text or null, got {type(jq_source).__name__}")
    programs = (payload.get("template_programs") or {}).get(doc.name) or {}
    if programs.keys() != (doc.template_jq or {}).keys():
        raise ValueError("the backup does not hold one rendered text for each of its template_jq programs")
    return TemplateRow(record_id, doc, fields, dict(programs), jq_source, _ownership(StateTemplateOwnership, ownership))


def declaration_row(entry: object) -> DeclarationRow:
    """The declaration ``entry`` holds."""
    fields = _fields(entry, "declaration")
    ownership, effective = fields.pop("ownership", None), fields.pop("effective_schema", None)
    if not isinstance(effective, dict):
        raise TypeError("the declaration row carries no effective_schema object")
    return DeclarationRow(_validated(StateDeclaration, fields), effective, _ownership(StateOwnership, ownership))


def attachment_row(entry: object) -> AttachmentRow:
    """The attachment ``entry`` holds."""
    fields = _fields(entry, "attachment")
    path = fields.get("path") or []
    validate_attach_path(path)
    return AttachmentRow(
        state=fields["state"],
        template=fields["template"],
        template_id=_record_id(fields.get("template_id"), "template_id"),
        path=list(path),
        parameters=dict(fields.get("parameters") or {}),
        declarations=dict(fields.get("declarations") or {}),
    )


def _fields(entry: object, kind: str) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise TypeError(f"{kind} row must be an object, got {type(entry).__name__}")
    return dict(entry)


def _record_id(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a text, got {type(value).__name__}")
    return value


def _ownership[M: BaseModel](model: type[M], value: object) -> M:
    if value is None:
        raise ValueError("the row carries no ownership")
    return _validated(model, value)


def _validated[M: BaseModel](model: type[M], value: object) -> M:
    try:
        return model.model_validate(value)
    except ValidationError as exc:
        raise ValueError(refusals_text(model, exc)) from exc
