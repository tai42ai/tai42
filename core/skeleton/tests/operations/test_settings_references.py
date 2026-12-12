"""The settings reader: every reference a setting's value names, each at its site under the setting's field."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

import pytest

from tai42_skeleton.operations.reference_graph import settings_references

from .._fakes.templated_setting import (
    HANDLER_ENV,
    NULLABLE_HANDLER_ENV,
    OTHER_PROMPT_ENV,
    PARENT_ENV,
    PROMPT_ENV,
    SHAPE_ENV,
    prompted_settings_registered,
)
from .._process_app import run_in_app_context

_MANIFEST = {
    "tools": [{"title": "slots", "module": "tests.tools._template_slot_fixtures", "include": ["render_items"]}],
}

_FAKE_ENVS = (PROMPT_ENV, OTHER_PROMPT_ENV, SHAPE_ENV, HANDLER_ENV, NULLABLE_HANDLER_ENV)

Rows = list[tuple[str, list[tuple[str, str, str | None]]]]


async def _rows(env: dict[str, str]) -> Rows:
    return [
        (setting.env_var, [(ref.name, ref.registry, ref.site) for ref in refs])
        for setting, refs in await settings_references(env)
        if setting.env_var in _FAKE_ENVS and refs
    ]


def _run(body: Callable[[], Awaitable[None]]) -> None:
    with prompted_settings_registered():
        run_in_app_context(_MANIFEST, body)


def test_each_templated_text_setting_is_read_at_its_field() -> None:
    async def body() -> None:
        env = {PROMPT_ENV: '{"id": "x/a"}', OTHER_PROMPT_ENV: '{"content": "{% include \'x/b\' %}"}'}
        assert await _rows(env) == [
            (PROMPT_ENV, [("x/a", "template", "prompt")]),
            (OTHER_PROMPT_ENV, [("x/b", "template", "other_prompt")]),
        ]

    _run(body)


def test_a_field_is_read_under_its_nesting_group_s_json_name() -> None:
    async def body() -> None:
        assert await _rows({PARENT_ENV: '{"prompt": {"id": "x/a"}}'}) == [(PROMPT_ENV, [("x/a", "template", "prompt")])]

    _run(body)


def test_an_unset_or_inline_setting_names_nothing() -> None:
    async def body() -> None:
        assert await _rows({}) == []
        assert await _rows({PROMPT_ENV: '{"content": "Summarize."}'}) == []

    _run(body)


def test_each_templated_text_a_model_setting_holds_is_read_at_its_path_in_document_order() -> None:
    async def body() -> None:
        value = {"expr": {"id": "x/a"}, "label": "x/c", "child": {"prompt": {"content": "{% include 'x/b' %}"}}}
        assert await _rows({SHAPE_ENV: json.dumps(value)}) == [
            (SHAPE_ENV, [("x/a", "template", "shape > expr"), ("x/b", "template", "shape > child.prompt")])
        ]

    _run(body)


def test_a_tool_call_a_setting_holds_is_read_over_its_tool_under_the_field_and_tool_kwargs() -> None:
    async def body() -> None:
        value = {"expr": {"id": "x/a"}, "tool": "render_items", "tool_kwargs": {"items": [{"id": "x/b"}]}}
        assert await _rows({HANDLER_ENV: json.dumps(value)}) == [
            (
                HANDLER_ENV,
                [
                    ("x/a", "template", "handler > expr"),
                    ("render_items", "tool", "handler"),
                    ("x/b", "template", "handler > tool_kwargs > items[0]"),
                ],
            )
        ]

    _run(body)


def test_a_tool_call_whose_nullable_kwargs_are_null_is_read_as_a_call_with_no_kwargs() -> None:
    async def body() -> None:
        value = {"tool": "render_items", "tool_kwargs": None}
        assert await _rows({NULLABLE_HANDLER_ENV: json.dumps(value)}) == [
            (NULLABLE_HANDLER_ENV, [("render_items", "tool", "nullable_handler")])
        ]

    _run(body)


def test_a_value_its_type_refuses_raises_naming_the_setting_and_each_position() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=f"(?s)^setting {PROMPT_ENV} is not a valid value: .*'content' or 'id'"):
            await settings_references({PROMPT_ENV: '{"id": "x/a", "content": ".a"}'})
        raw = json.dumps({"child": {"prompt": {"id": "x/a", "content": "x/hidden"}}, "label": ["x/label"]})
        with pytest.raises(ValueError, match=f"^setting {SHAPE_ENV} is not a valid value: ") as refused:
            await settings_references({SHAPE_ENV: raw})
        text = str(refused.value)
        assert "label: Input should be a valid string" in text
        assert "child.prompt: Value error, a templated text takes 'content' or 'id', not both" in text
        assert "x/label" not in text

    _run(body)


def test_kwargs_without_a_tool_are_refused_naming_the_setting_and_the_path() -> None:
    async def body() -> None:
        with pytest.raises(
            ValueError, match=f"^setting {HANDLER_ENV} is not a valid value: tool_kwargs without a tool$"
        ):
            await settings_references({HANDLER_ENV: json.dumps({"tool_kwargs": {"items": []}})})

    _run(body)
