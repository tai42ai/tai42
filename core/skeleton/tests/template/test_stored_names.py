"""The stored ids a templated text names (its id, or each literal name its body loads), and whether it reads one."""

from __future__ import annotations

from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef

from tai42_skeleton.template.stored_names import names_stored_text, stored_ids_named
from tai42_skeleton.template.stored_refs import hook_template_refs


def test_a_by_id_text_names_its_id() -> None:
    assert stored_ids_named(TemplatedText(id="jq/gate")) == ["jq/gate"]


def test_an_inline_body_names_each_literal_include_import_and_extends_once() -> None:
    body = '{% extends "base/page" %}{% include "parts/a" %}{% import "macros/m" as m %}{% include "parts/a" %}'
    assert stored_ids_named(TemplatedText(content=body)) == ["base/page", "parts/a", "macros/m"]


def test_an_inline_body_loading_nothing_or_a_computed_name_names_nothing() -> None:
    assert stored_ids_named(TemplatedText(content=".ready")) == []
    assert stored_ids_named(TemplatedText(content="{% include name %}")) == []


def test_a_text_reads_a_stored_text_by_id_or_by_a_literal_or_computed_load_name() -> None:
    assert names_stored_text(TemplatedText(id="jq/gate"))
    assert names_stored_text(TemplatedText(content='{% include "parts/a" %}'))
    assert names_stored_text(TemplatedText(content='{% include "parts/" ~ "a" %}'))
    assert names_stored_text(TemplatedText(content="{% import name as m %}"))


def test_a_text_loading_nothing_or_not_parsing_reads_no_stored_text() -> None:
    assert not names_stored_text(TemplatedText(content=".ready"))
    assert not names_stored_text(TemplatedText(content="{{ .x }}{% include %}"))


def test_a_hook_s_inline_condition_including_a_stored_file_is_a_reference_at_its_site() -> None:
    params = HookParams(
        owner="o",
        name="h",
        topic="t",
        target_kind="tool",
        target_name="noop",
        condition=TemplatedText(content='{% include "x/gate" %}'),
    )
    assert hook_template_refs(params) == [TemplateRef(id="x/gate", site="condition")]


def test_binding_template_refs_answers_each_stored_id_at_its_site_in_field_order():
    from tai42_contract.states import StateBinding

    from tai42_skeleton.template.stored_refs import binding_template_refs

    binding = StateBinding.model_validate(
        {
            "states": [
                {
                    "state": "counter",
                    "subject_expr": {"id": "jq/subject.jq"},
                    "scope_expr": {"content": "true"},
                    "input_injections": [
                        {"template_jq": "seed", "params": {"id": "jq/params.jq"}, "into": "a"},
                        {"jq": {"id": "jq/inject.jq"}, "into": "b"},
                    ],
                    "updates": [
                        {"template_jq": "bump", "adapter": {"id": "jq/adapter.jq"}, "op_id": {"id": "jq/op.jq"}},
                        {"jq": {"id": "jq/custom.jq"}},
                    ],
                },
                {
                    "state": "other",
                    "subject_expr": {"content": ".key"},
                    "scope_expr": {"id": "jq/scope.jq"},
                },
            ]
        }
    )
    refs = binding_template_refs(binding)
    assert [(r.id, r.site) for r in refs] == [
        ("jq/subject.jq", "states[0].subject_expr"),
        ("jq/params.jq", "states[0].input_injections[0].params"),
        ("jq/inject.jq", "states[0].input_injections[1].jq"),
        ("jq/adapter.jq", "states[0].updates[0].adapter"),
        ("jq/op.jq", "states[0].updates[0].op_id"),
        ("jq/custom.jq", "states[0].updates[1].jq"),
        ("jq/scope.jq", "states[1].scope_expr"),
    ]


def test_binding_template_refs_answers_nothing_for_inline_content_that_loads_no_stored_file():
    from tai42_contract.states import StateBinding

    from tai42_skeleton.template.stored_refs import binding_template_refs

    binding = StateBinding.model_validate(
        {"states": [{"state": "counter", "subject_expr": {"content": ".key"}, "updates": [{"jq": {"content": "[]"}}]}]}
    )
    assert binding_template_refs(binding) == []


def test_binding_template_refs_answers_a_stored_file_an_inline_slot_includes():
    from tai42_contract.states import StateBinding

    from tai42_skeleton.template.stored_refs import binding_template_refs

    binding = StateBinding.model_validate(
        {"states": [{"state": "counter", "subject_expr": {"content": '{% include "jq/key" %}'}}]}
    )
    assert binding_template_refs(binding) == [TemplateRef(id="jq/key", site="states[0].subject_expr")]
