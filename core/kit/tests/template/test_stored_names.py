"""The stored ids a templated text names (its id, or each literal name its body loads), and whether it reads one."""

from __future__ import annotations

from tai42_contract.template import TemplatedText

from tai42_kit.template.stored_names import reads_stored_text, stored_ids_named


def test_a_by_id_text_names_its_id() -> None:
    assert stored_ids_named(TemplatedText(id="jq/gate")) == ["jq/gate"]


def test_an_inline_body_names_each_literal_include_import_and_extends_once() -> None:
    body = '{% extends "base/page" %}{% include "parts/a" %}{% import "macros/m" as m %}{% include "parts/a" %}'
    assert stored_ids_named(TemplatedText(content=body)) == ["base/page", "parts/a", "macros/m"]


def test_an_inline_body_names_an_include_under_ignore_missing_and_each_one_of_a_list() -> None:
    body = '{% include "parts/extra" ignore missing %}{% include ["parts/custom", "parts/default"] %}'
    assert stored_ids_named(TemplatedText(content=body)) == ["parts/extra", "parts/custom", "parts/default"]


def test_the_required_ids_leave_out_one_named_only_under_ignore_missing() -> None:
    optional = '{% include "parts/a" ignore missing %}{% include ["parts/b", "parts/c"] ignore missing %}'
    assert stored_ids_named(TemplatedText(content=optional), required_only=True) == []
    both = optional + '{% include "parts/b" %}{% import "macros/m" as m %}'
    assert stored_ids_named(TemplatedText(content=both), required_only=True) == ["parts/b", "macros/m"]
    assert stored_ids_named(TemplatedText(id="jq/gate"), required_only=True) == ["jq/gate"]


def test_an_inline_body_loading_nothing_or_a_computed_name_names_nothing() -> None:
    assert stored_ids_named(TemplatedText(content=".ready")) == []
    assert stored_ids_named(TemplatedText(content="{% include name %}")) == []


def test_a_text_reads_a_stored_text_by_id_or_by_a_literal_or_computed_load_name() -> None:
    assert reads_stored_text(TemplatedText(id="jq/gate"))
    assert reads_stored_text(TemplatedText(content='{% include "parts/a" %}'))
    assert reads_stored_text(TemplatedText(content='{% include "parts/" ~ "a" %}'))
    assert reads_stored_text(TemplatedText(content="{% import name as m %}"))


def test_a_text_loading_nothing_or_not_parsing_reads_no_stored_text() -> None:
    assert not reads_stored_text(TemplatedText(content=".ready"))
    assert not reads_stored_text(TemplatedText(content="{{ .x }}{% include %}"))
