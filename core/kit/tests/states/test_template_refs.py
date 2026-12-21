"""The stored ids a state declaration and a state-template document name, at their sites."""

from __future__ import annotations

from tai42_contract.states.models import StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef

from tai42_kit.states.template_refs import (
    declaration_template_refs,
    state_template_program_bodies,
    state_template_program_refs,
    state_template_template_refs,
)

from ._template_documents import template_doc


def _document() -> StateTemplateDocument:
    """A document naming a stored id at every slot, one by an inline body that includes it."""
    return StateTemplateDocument.model_validate(
        template_doc(
            schema={"id": "schemas/base"},
            declarations={"schema": {"type": "object"}, "check": {"id": "jq/check"}},
            template_jq={"due": {"purpose": "input", "jq": {"content": '{% include "jq/due" %}'}}},
            reconcile={
                "orphans": {"id": "jq/orphans"},
                "close": {"content": "[]"},
                "input": {"schema": {"type": "object"}, "check": {"id": "jq/input"}},
            },
        )
    )


def test_a_document_names_its_schema_then_each_program_s_stored_ids_in_document_order() -> None:
    programs = [
        TemplateRef(id="jq/check", site="declarations.check"),
        TemplateRef(id="jq/due", site="template_jq.due.jq"),
        TemplateRef(id="jq/orphans", site="reconcile.orphans"),
        TemplateRef(id="jq/input", site="reconcile.input.check"),
    ]
    assert state_template_program_refs(_document()) == programs
    assert state_template_template_refs(_document()) == [TemplateRef(id="schemas/base", site="schema"), *programs]


def test_every_program_body_is_listed_by_id_or_inline() -> None:
    assert [site for site, _ in state_template_program_bodies(_document())] == [
        "declarations.check",
        "template_jq.due.jq",
        "reconcile.orphans",
        "reconcile.close",
        "reconcile.input.check",
    ]


def test_a_document_of_inline_slots_loading_nothing_names_nothing() -> None:
    assert state_template_template_refs(StateTemplateDocument.model_validate(template_doc())) == []


def test_a_declaration_names_its_by_id_schema() -> None:
    by_id = StateDeclaration.model_construct(schema_=TemplatedText(id="schemas/base"))
    assert declaration_template_refs(by_id) == [TemplateRef(id="schemas/base", site="schema")]
    assert declaration_template_refs(StateDeclaration.model_construct(schema_={"type": "object"})) == []
