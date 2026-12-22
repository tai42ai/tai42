"""The stored template ids a state declaration and a state template document name, at their sites.

The state write doors check these before anything renders, the template delete doors
read the same lists to find what still names an id, and a stored-text write walks the program
bodies to find the templates whose programs read the text it writes.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.states.models import StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef

from tai42_kit.template.stored_names import stored_ids_named


def _ref(text: Any, site: str) -> list[TemplateRef]:
    if not isinstance(text, TemplatedText):
        return []
    return [TemplateRef(id=resource_id, site=site) for resource_id in stored_ids_named(text)]


def declaration_template_refs(decl: StateDeclaration) -> list[TemplateRef]:
    """The declaration's base ``schema`` when it is given by stored id (site ``schema``)."""
    return _ref(decl.schema_, "schema")


def state_template_template_refs(doc: StateTemplateDocument) -> list[TemplateRef]:
    """Every slot of ``doc`` given by stored id, in document order.

    Sites: ``schema``, then the program bodies of :func:`state_template_program_refs`.
    """
    return _ref(doc.schema_, "schema") + state_template_program_refs(doc)


def state_template_program_refs(doc: StateTemplateDocument) -> list[TemplateRef]:
    """Every jq program body of ``doc`` given by stored id, in document order.

    Sites: those of :func:`state_template_program_bodies`.
    """
    return [ref for site, text in state_template_program_bodies(doc) for ref in _ref(text, site)]


def state_template_program_bodies(doc: StateTemplateDocument) -> list[tuple[str, TemplatedText]]:
    """Every jq program body of ``doc``, by id or inline, with its site, in document order.

    Sites: ``declarations.check``, ``template_jq.<name>.jq`` and ``reconcile.orphans|close|input.check``.
    """
    bodies: list[tuple[str, TemplatedText]] = []
    if doc.declarations is not None and doc.declarations.check is not None:
        bodies.append(("declarations.check", doc.declarations.check))
    bodies.extend((f"template_jq.{name}.jq", program.jq) for name, program in (doc.template_jq or {}).items())
    if doc.reconcile is not None:
        bodies.append(("reconcile.orphans", doc.reconcile.orphans))
        bodies.append(("reconcile.close", doc.reconcile.close))
        if doc.reconcile.input is not None and doc.reconcile.input.check is not None:
            bodies.append(("reconcile.input.check", doc.reconcile.input.check))
    return bodies


__all__ = [
    "declaration_template_refs",
    "state_template_program_bodies",
    "state_template_program_refs",
    "state_template_template_refs",
]
