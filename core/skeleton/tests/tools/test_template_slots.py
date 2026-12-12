"""The input-annotation reader: where a tool's run input holds a ``TemplatedText`` or a tool call, and what it names."""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastmcp.tools.tool_transform import TransformedTool
from pydantic import TypeAdapter, ValidationError
from tai42_kit.typed_stored_refs import TemplatedTextAt, ToolCall

from tai42_skeleton.app import instance
from tai42_skeleton.operations.reference_graph import kwargs_references
from tai42_skeleton.template.stored_names import stored_ids_named
from tai42_skeleton.tools.binding.surface import add_surface_tool, remove_surface_tool
from tai42_skeleton.tools.template_slots import annotated_stored_refs, tool_input_annotations

from .._process_app import run_in_app_context

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "slots",
            "module": "tests.tools._template_slot_fixtures",
            "include": [
                "render_items",
                "shaped_answer",
                "opaque_payload",
                "judge_state",
                "dispatch_handler",
                "call_with",
                "dispatch_listed",
                "call_marked_in_union",
                "call_without_tool",
                "render_dataclass",
            ],
        },
        {"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"], "extensions": {"echo": [["jqpass"]]}},
        {"title": "refs", "module": "tests.presets._ref_fixtures", "include": ["jq_refs_tool"]},
    ],
    "agents": [
        {"title": "ag", "module": "tests.routers._authoring_fixtures", "include": ["tools_agent"]},
        {
            "title": "call",
            "module": "tests.tools._tool_call_agent_fixtures",
            "include": ["call_agent", "call_marked_in_union_agent"],
        },
    ],
}


def _ids(refs: list[TemplatedTextAt | ToolCall]) -> list[tuple[str, str]]:
    return [
        (ref.path, resource_id)
        for ref in refs
        if isinstance(ref, TemplatedTextAt)
        for resource_id in stored_ids_named(ref.text)
    ]


def test_a_list_field_yields_each_templated_text_by_index() -> None:
    async def body() -> None:
        refs = await annotated_stored_refs("render_items", {"items": [{"content": "a"}, {"id": "t/one"}]})
        assert [ref.path for ref in refs] == ["items[0]", "items[1]"]
        assert _ids(refs) == [("items[1]", "t/one")]

    run_in_app_context(_MANIFEST, body)


def test_a_union_settles_on_the_arm_the_run_settles_on() -> None:
    async def body() -> None:
        by_id = {"question": "q", "response_format": {"id": "schemas/x"}}
        assert _ids(await annotated_stored_refs("shaped_answer", by_id)) == [("response_format", "schemas/x")]
        schema = {"question": "q", "response_format": {"type": "object", "properties": {}}}
        assert await annotated_stored_refs("shaped_answer", schema) == []

    run_in_app_context(_MANIFEST, body)


def test_a_self_nesting_spec_is_read_at_every_depth() -> None:
    async def body() -> None:
        kwargs = {
            "system_prompt": {"id": "prompts/a"},
            "subagents": [
                {"subagents": [{"system_prompt": {"id": "prompts/c"}}], "system_prompt": {"id": "prompts/b"}}
            ],
        }
        assert _ids(await annotated_stored_refs("tools_agent", kwargs)) == [
            ("system_prompt", "prompts/a"),
            ("subagents[0].system_prompt", "prompts/b"),
            ("subagents[0].subagents[0].system_prompt", "prompts/c"),
        ]

    run_in_app_context(_MANIFEST, body)


def test_an_agents_annotations_carry_its_field_constraints() -> None:
    async def body() -> None:
        annotations = await tool_input_annotations("tools_agent")
        assert annotations is not None
        adapter: TypeAdapter[Any] = TypeAdapter(annotations["max_steps"])
        assert adapter.validate_python(2) == 2
        with pytest.raises(ValidationError):
            adapter.validate_python(0)

    run_in_app_context(_MANIFEST, body)


def test_a_tool_with_no_python_function_answers_none() -> None:
    async def body() -> None:
        fast_mcp = instance.app._fast_mcp
        view = TransformedTool.from_tool(await instance.app.tools.get_tool("render_items"), name="render_items_view")
        add_surface_tool(fast_mcp, view)
        try:
            assert await tool_input_annotations("render_items_view") is None
            assert await annotated_stored_refs("render_items_view", {"items": [{"id": "t/one"}]}) == []
        finally:
            remove_surface_tool(fast_mcp, "render_items_view")

    run_in_app_context(_MANIFEST, body)


def test_a_value_the_annotation_refuses_is_a_value_free_error() -> None:
    async def body() -> None:
        refusal = (
            "system_prompt is not a valid value for tool 'tools_agent': "
            "Input should be a valid dictionary or instance of TemplatedText"
        )
        with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):
            await annotated_stored_refs("tools_agent", {"system_prompt": 5})

    run_in_app_context(_MANIFEST, body)


def test_kwargs_the_walk_cannot_read_are_a_value_error_naming_the_field() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match="without a tool") as caught:
            await annotated_stored_refs("dispatch_handler", {"handler": {"tool_kwargs": {"k": 1}}})
        assert (
            str(caught.value)
            == "handler is not a valid value for tool 'dispatch_handler': handler.tool_kwargs without a tool"
        )

    run_in_app_context(_MANIFEST, body)


_OWN_PAIR_TOOLS = pytest.mark.parametrize("tool", ["call_with", "call_agent"], ids=["signature", "tool-input"])


@_OWN_PAIR_TOOLS
def test_a_tool_call_declared_on_the_input_s_own_fields_is_read_at_the_input(tool: str) -> None:
    async def body() -> None:
        kwargs = {"tool": "render", "tool_kwargs": {"items": [{"id": "x/private"}]}}
        assert await annotated_stored_refs(tool, kwargs) == [
            ToolCall(path="", tool="render", kwargs={"items": [{"id": "x/private"}]})
        ]

    run_in_app_context(_MANIFEST, body)


@_OWN_PAIR_TOOLS
@pytest.mark.parametrize(
    ("kwargs", "refusal"),
    [
        ({"tool_kwargs": {"a": 1}}, "tool_kwargs without a tool"),
        ({"tool": 5, "tool_kwargs": {}}, "tool is no tool name"),
    ],
    ids=["kwargs-without-a-tool", "tool-not-a-string"],
)
def test_an_input_s_own_tool_call_the_walk_cannot_read_is_a_value_error_naming_it(
    tool: str, kwargs: dict[str, Any], refusal: str
) -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=r"^tool_kwargs is not a valid value") as caught:
            await annotated_stored_refs(tool, kwargs)
        assert str(caught.value) == f"tool_kwargs is not a valid value for tool {tool!r}: {refusal}"

    run_in_app_context(_MANIFEST, body)


@_OWN_PAIR_TOOLS
def test_an_input_s_own_tool_given_with_no_kwargs_names_nothing(tool: str) -> None:
    async def body() -> None:
        assert await annotated_stored_refs(tool, {"tool": "render"}) == []

    run_in_app_context(_MANIFEST, body)


@pytest.mark.parametrize(
    "tool", ["call_marked_in_union", "call_marked_in_union_agent"], ids=["signature", "tool-input"]
)
def test_an_input_marking_its_kwargs_inside_their_type_is_refused_before_any_value_is_read(tool: str) -> None:
    async def body() -> None:
        kwargs = {"tool": "render", "tool_kwargs": 5}
        with pytest.raises(ValueError, match=r"^tool_kwargs of tool .* cannot be read") as caught:
            await annotated_stored_refs(tool, kwargs)
        assert str(caught.value) == (
            f"tool_kwargs of tool {tool!r} cannot be read: tool_kwargs carries the tool-kwargs mark inside its type "
            "rather than on the whole field, so the stored files it names cannot be read; mark the whole field's type"
        )

    run_in_app_context(_MANIFEST, body)


def test_a_nested_marked_field_that_is_no_mapping_is_refused_before_any_value_is_read() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=r"^h of tool 'dispatch_listed' cannot be read") as caught:
            await annotated_stored_refs("dispatch_listed", {"h": {"tool": "t", "tool_kwargs": "not a list"}})
        assert str(caught.value) == (
            "h of tool 'dispatch_listed' cannot be read: h.tool_kwargs carries the tool-kwargs mark on a field that "
            "is no mapping, so the stored files it names cannot be read; declare it a mapping"
        )

    run_in_app_context(_MANIFEST, body)


def test_marked_kwargs_with_no_tool_field_beside_them_are_refused_before_any_value_is_read() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=r"^tool_kwargs of tool 'call_without_tool' cannot be read") as caught:
            await annotated_stored_refs("call_without_tool", {"tool_kwargs": 5})
        assert str(caught.value) == (
            "tool_kwargs of tool 'call_without_tool' cannot be read: tool_kwargs takes the kwargs of the tool its "
            "sibling 'tool' names, and that sibling is no string field, so the stored files it names cannot be read; "
            "declare 'tool' a string field beside it"
        )

    run_in_app_context(_MANIFEST, body)


def test_an_input_field_of_a_kind_the_platform_does_not_read_is_refused_before_any_value_is_read() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=r"^spec of tool 'render_dataclass' cannot be read") as caught:
            await annotated_stored_refs("render_dataclass", {"spec": 5})
        assert str(caught.value) == (
            "spec of tool 'render_dataclass' cannot be read: spec takes a value of a kind the platform does not read; "
            "declare it a templated text, a model, a list, a tuple, a set, a typed mapping or a scalar"
        )

    run_in_app_context(_MANIFEST, body)


def test_a_base_declaring_a_template_extractor_has_its_annotations_unread() -> None:
    async def body() -> None:
        refs = await kwargs_references("jq_refs_tool", {"prompt": {"id": "t/one"}}, "fixed_kwargs", body_root=True)
        assert [(ref.name, ref.registry, ref.site) for ref in refs] == [("jq/missing", "template", "node 'fetch' expr")]

    run_in_app_context(_MANIFEST, body)


def test_an_extension_branch_presents_its_own_field_beside_the_bases() -> None:
    async def body() -> None:
        annotations = await tool_input_annotations("echo_jqpass")
        assert annotations is not None
        assert list(annotations) == ["text", "jq_expression"]
        refs = await annotated_stored_refs("echo_jqpass", {"text": "hi", "jq_expression": {"id": "jq/x"}})
        assert _ids(refs) == [("jq_expression", "jq/x")]

    run_in_app_context(_MANIFEST, body)


def test_an_any_field_is_not_read() -> None:
    async def body() -> None:
        assert await annotated_stored_refs("opaque_payload", {"payload": {"id": "t/one"}}) == []

    run_in_app_context(_MANIFEST, body)


def test_json_value_fields_at_any_depth_are_not_read() -> None:
    async def body() -> None:
        kwargs = {
            "state": {"id": "t/one"},
            "questions": {"q": {"instructions": {"id": "t/two"}, "criteria": {"id": "t/three"}}},
        }
        assert await annotated_stored_refs("judge_state", kwargs) == []

    run_in_app_context(_MANIFEST, body)


def test_a_name_the_registry_does_not_serve_answers_none() -> None:
    async def body() -> None:
        assert await tool_input_annotations("ghost") is None
        assert await annotated_stored_refs("ghost", {"system_prompt": {"id": "prompts/a"}}) == []

    run_in_app_context(_MANIFEST, body)


def test_a_key_that_is_not_a_field_is_not_read() -> None:
    async def body() -> None:
        assert await annotated_stored_refs("render_items", {"extra": {"id": "t/one"}}) == []

    run_in_app_context(_MANIFEST, body)
