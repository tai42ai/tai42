"""Every door that carries a form checks the form's date keys, so a senseless one is refused when the form is built."""

from __future__ import annotations

import ast
from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.guarded_paths import unguarded_doors
from _whole_repo_checks.instances import shipped_classes
from _whole_repo_checks.source_calls import product_calls, product_modules

ROOT = Path(__file__).resolve().parents[2]

_CHECK = "tai42_contract.interactions.models.form_dates.check_form_date_rules"
# What a form carries beside its schema: the values it opens with, and its pages.
_FORM_PARTS = ("FormData", "FormPage")


def _form_doors() -> dict[str, str]:
    """Each class with a field that holds a part of a form, and each function that builds one, with its place."""
    modules = product_modules(ROOT)
    parts = shipped_classes(modules, *_FORM_PARTS)
    doors = {
        f"{module.name}.{node.name}": f"{module.path}:{node.lineno}"
        for module in modules
        for node in ast.walk(module.tree)
        if isinstance(node, ast.ClassDef)
        and any(isinstance(item, ast.AnnAssign) and parts.annotated_by(module, item.annotation) for item in node.body)
    }
    return doors | {call.door: call.place for call in product_calls(ROOT) if parts.made_by(call)}


def test_every_form_carrier_checks_the_date_keys() -> None:
    doors = _form_doors()
    assert doors
    open_doors = unguarded_doors(ROOT, doors, {_CHECK})
    unguarded = [
        DoorBehaviour.FORM_DATE_RULES.unguarded(door, doors[door], "carries a form check_form_date_rules never read")
        for door in sorted(open_doors)
    ]
    report = door_report(ROOT, DoorBehaviour.FORM_DATE_RULES, unguarded)
    assert not report, report
