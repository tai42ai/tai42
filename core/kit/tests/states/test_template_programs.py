"""The compile of a state template's program bodies: every ``template_jq`` and ``reconcile`` body and the
declarations check compile with exactly the variables their evaluators bind, or the save is refused."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("jq")

from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.template import TemplatedText

from tai42_kit.states.template_jq import TemplateJqCompileError
from tai42_kit.states.templates import StateTemplate, validate_template
from tai42_kit.states.templates.programs import (
    compile_programs,
    compile_programs_reading_no_stored_text,
    template_jq_refusal,
)
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_library_provider import pinned

from ._template_documents import program_template_doc, template_doc

pytestmark = pytest.mark.usefixtures("empty_jq_library")


async def _inline_content(text: TemplatedText) -> str:
    assert text.content is not None
    return text.content


async def _compiled(doc: dict) -> StateTemplate:
    """``doc`` validated, then every inline program body compiled as the save door compiles it."""
    template = validate_template(doc)
    await compile_programs(template, _inline_content)
    return template


async def test_declarations_check_compiles() -> None:
    ok = template_doc(
        declarations={
            "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
            "check": {"content": ".n > 0"},
        }
    )
    template = await _compiled(ok)
    assert template.declarations is not None
    assert template.declarations.check == TemplatedText(content=".n > 0")
    bad = template_doc(declarations={"schema": {"type": "object"}, "check": {"content": "this is (not jq"}})
    with pytest.raises(TemplateValidationError, match="declarations check is refused"):
        await _compiled(bad)


async def test_input_declared_params_ride_the_single_params_object() -> None:
    # A declared param arrives as ``$params.<key>``, never a bare ``$<name>``.
    # A body reading the bare ``$run`` references an undeclared variable and is refused.
    with pytest.raises(TemplateValidationError, match="template_jq 'v' is refused"):
        await _compiled(
            program_template_doc(
                template_jq={"v": {"purpose": "input", "params": ["run"], "jq": {"content": "{run: $run}"}}}
            )
        )


async def test_input_program_may_call_a_sibling_by_name_in_dependency_order() -> None:
    # ``due_set`` calls the sibling ``tjq_anything_due({})``; the compile prelude emits the
    # sibling def first, so the reference resolves.
    template = await _compiled(
        program_template_doc(
            template_jq={
                "anything_due": {"purpose": "input", "jq": {"content": "(.ledger // []) | length > 0"}},
                "due_set": {
                    "purpose": "input",
                    "jq": {"content": "if tjq_anything_due({}) then (.ledger // []) else [] end"},
                },
            }
        )
    )
    assert set(template.template_jq) == {"anything_due", "due_set"}


async def test_input_program_reference_cycle_is_a_loud_refusal() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'a' is refused"):
        await _compiled(
            program_template_doc(
                template_jq={
                    "a": {"purpose": "input", "jq": {"content": "tjq_b({})"}},
                    "b": {"purpose": "input", "jq": {"content": "tjq_a({})"}},
                }
            )
        )


async def test_non_compiling_program_jq_is_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'bad' is refused"):
        await _compiled(
            program_template_doc(template_jq={"bad": {"purpose": "input", "jq": {"content": "this is (not jq"}}})
        )


async def test_program_using_parameters_and_declarations_variables_compiles() -> None:
    template = await _compiled(
        program_template_doc(
            declarations={"schema": {"type": "object"}},
            template_jq={"scoped": {"purpose": "input", "jq": {"content": "$parameters + $declarations | .ledger"}}},
        )
    )
    assert "scoped" in template.template_jq


async def test_non_compiling_update_jq_is_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'bad' is refused"):
        await _compiled(
            program_template_doc(
                template_jq={"bad": {"purpose": "update", "writes": [["ledger"]], "jq": {"content": "this is (not jq"}}}
            )
        )


async def test_update_may_call_an_input_program_by_name() -> None:
    # An update program's jq may call an input program by its relative name; the compile
    # prepends the sibling input-program prelude exactly as the evaluator does, so a
    # reference over the record subtree (its ``.``) resolves.
    template = await _compiled(
        program_template_doc(
            template_jq={
                "anything_due": {"purpose": "input", "jq": {"content": "(.ledger // []) | length > 0"}},
                "act": {
                    "purpose": "update",
                    "writes": [["ledger"]],
                    "jq": {
                        "content": (
                            'if (. | tjq_anything_due({})) then [{op: "set", path: ["ledger"], value: []}] else [] end'
                        )
                    },
                },
            }
        )
    )
    assert template.template_jq["act"].purpose == "update"
    assert template.template_jq["anything_due"].purpose == "input"


async def test_reconcile_non_compiling_jq_is_refused() -> None:
    with pytest.raises(TemplateValidationError, match="reconcile orphans is refused"):
        await _compiled(
            program_template_doc(
                reconcile={
                    "orphans": {"content": "this is (not jq"},
                    "close": {"content": "[]"},
                }
            )
        )


_REFUSED_BODY = {"content": "this is (not jq"}
_LIBRARY_BODY = {"content": "private"}
_STORED_BODY = {"id": "programs/body"}
_EMPTY_LIST = {"content": "[]"}


async def test_the_bodies_reading_no_stored_text_compile_and_the_others_are_never_rendered() -> None:
    # A body by id and an inline one that includes a stored text are left to their use; the
    # ``template_jq`` section compiles whole, so one such program leaves its siblings too.
    template = validate_template(
        program_template_doc(
            declarations={"schema": {"type": "object"}, "check": _STORED_BODY},
            template_jq={
                "stored": {"purpose": "input", "jq": {"content": "{% include 'programs/body' %}"}},
                "sibling": {"purpose": "input", "jq": _REFUSED_BODY},
            },
            reconcile={
                "orphans": _STORED_BODY,
                "close": _EMPTY_LIST,
                "input": {"schema": {"type": "object"}, "check": _EMPTY_LIST},
            },
        )
    )
    rendered: list[TemplatedText] = []

    async def _recorded(text: TemplatedText) -> str:
        rendered.append(text)
        return await _inline_content(text)

    await compile_programs_reading_no_stored_text(template, _recorded)
    assert rendered == [TemplatedText(content="[]"), TemplatedText(content="[]")]


@pytest.mark.parametrize(
    ("section", "refusal"),
    [
        ({"declarations": {"schema": {"type": "object"}, "check": _REFUSED_BODY}}, "declarations check is refused"),
        ({"template_jq": {"bad": {"purpose": "input", "jq": _REFUSED_BODY}}}, "template_jq 'bad' is refused"),
        (
            {"reconcile": {"orphans": _STORED_BODY, "close": _REFUSED_BODY}},
            "reconcile close is refused",
        ),
    ],
    ids=["check", "template_jq", "reconcile"],
)
async def test_a_body_reading_no_stored_text_is_refused_where_it_does_not_compile(section: dict, refusal: str) -> None:
    template = validate_template(program_template_doc(**section))
    with pytest.raises(TemplateValidationError, match=refusal):
        await compile_programs_reading_no_stored_text(template, _inline_content)


@pytest.mark.parametrize("compiled", [compile_programs, compile_programs_reading_no_stored_text])
@pytest.mark.parametrize(
    ("section", "refusal"),
    [
        ({"declarations": {"schema": {"type": "object"}, "check": _LIBRARY_BODY}}, "declarations check"),
        ({"template_jq": {"calling": {"purpose": "input", "jq": _LIBRARY_BODY}}}, "template_jq 'calling'"),
        ({"reconcile": {"orphans": _LIBRARY_BODY, "close": _EMPTY_LIST}}, "reconcile orphans"),
    ],
    ids=["check", "template_jq", "reconcile"],
)
async def test_every_body_compiles_in_the_view_its_caller_binds(compiled: Any, section: dict, refusal: str) -> None:
    library = build_library(
        {"private.jq": "def private: true;"},
        owners={"private.jq": "alice"},
        readers={"private.jq": frozenset({"alice"})},
    )
    template = validate_template(program_template_doc(**section))
    with pinned(library.view_of("alice")):
        await compiled(template, _inline_content)
    with (
        pinned(library.view_of("bob")),
        pytest.raises(TemplateValidationError, match=f"{refusal} is refused: private/0 is not defined"),
    ):
        await compiled(template, _inline_content)


async def test_reconcile_programs_compile_with_the_variables_they_run_with() -> None:
    template = await _compiled(
        program_template_doc(
            reconcile={
                "orphans": {"content": "[$parameters, $declarations, $previous] | []"},
                "input": {
                    "schema": {"type": "object"},
                    "check": {"content": ".reason | IN($declarations.reasons[], $previous.reasons[], $parameters.r)"},
                },
                "close": {
                    "content": "[$input.reason, $orphan.label, $declarations, $previous, $parameters] | []",
                },
            }
        )
    )
    assert template.reconcile is not None


@pytest.mark.parametrize(
    ("label", "over"),
    [
        ("orphans", {"orphans": {"content": "$orphan"}}),
        ("input check", {"input": {"schema": {"type": "object"}, "check": {"content": "$input.reason"}}}),
        ("close", {"close": {"content": "$other"}}),
    ],
)
async def test_a_reconcile_program_reading_an_unbound_variable_is_refused(label: str, over: dict[str, Any]) -> None:
    reconcile = {"orphans": {"content": "[]"}, "close": {"content": "[]"}, **over}
    with pytest.raises(TemplateValidationError, match=rf"^template 'demo' reconcile {label} is refused: "):
        await _compiled(program_template_doc(reconcile=reconcile))


def test_the_refusal_names_the_program_and_carries_jq_s_message() -> None:
    exc = TemplateJqCompileError("peek", JqProgramError("jq: error: syntax error"))
    assert template_jq_refusal(exc) == "template_jq 'peek' is refused: jq: error: syntax error"
