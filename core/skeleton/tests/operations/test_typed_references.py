"""The reference graph's resolver of a typed walk: a templated text's stored ids, a tool call over its tool."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.template import TemplatedText
from tai42_kit.typed_stored_refs import TemplatedTextAt, ToolCall
from tests._fakes.memory_storage import InMemoryTextStorage

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.operations.reference_graph import (
    MAX_REFERENCE_DEPTH,
    ReferenceShapeError,
    assert_blob_references_resolve,
    kwargs_references,
    typed_references,
)
from tai42_skeleton.tools.template_slots import annotated_stored_refs

from .._fakes.stored_file_ownership import install_held_stored_files
from .._process_app import run_in_app_context

_MANIFEST = {
    "tools": [
        {
            "title": "slots",
            "module": "tests.tools._template_slot_fixtures",
            "include": ["render_items", "dispatch_handler", "call_with"],
        },
    ],
}

_RENDER_CALL = {"tool": "render_items", "tool_kwargs": {"items": [{"id": "t/one"}]}}


def _rows(refs: list[Any]) -> list[tuple[str, str, str, str | None]]:
    return [(ref.kind, ref.name, ref.registry, ref.site) for ref in refs]


def test_a_text_s_stored_id_is_a_template_reference_and_a_tool_call_its_tool_then_its_kwargs_own_references() -> None:
    async def body() -> None:
        items = [
            TemplatedTextAt(path="expr", text=TemplatedText(id="t/a")),
            ToolCall(path="", tool="render_items", kwargs=_RENDER_CALL["tool_kwargs"]),
        ]
        assert _rows(await typed_references(items, "handler")) == [
            ("stored id", "t/a", "template", "handler > expr"),
            ("composed tool", "render_items", "tool", "handler"),
            ("stored id", "t/one", "template", "handler > tool_kwargs > items[0]"),
        ]

    run_in_app_context(_MANIFEST, body)


def test_a_tool_s_input_holding_a_tool_call_yields_it_and_the_blob_walk_reads_it_over_its_tool() -> None:
    async def body() -> None:
        kwargs = {"handler": _RENDER_CALL}
        assert await annotated_stored_refs("dispatch_handler", kwargs) == [
            ToolCall(path="handler", tool="render_items", kwargs={"items": [{"id": "t/one"}]})
        ]
        refs = await kwargs_references("dispatch_handler", kwargs, "fixed_kwargs", body_root=True)
        assert _rows(refs) == [
            ("composed tool", "render_items", "tool", "handler"),
            ("stored id", "t/one", "template", "handler > tool_kwargs > items[0]"),
        ]

    run_in_app_context(_MANIFEST, body)


def test_a_tool_call_chain_deeper_than_the_bound_is_refused() -> None:
    async def body() -> None:
        call: dict[str, Any] = _RENDER_CALL
        for _ in range(MAX_REFERENCE_DEPTH + 1):
            call = {"tool": "dispatch_handler", "tool_kwargs": {"handler": call}}
        with pytest.raises(ReferenceShapeError, match=r"nests more than 32 levels deep$"):
            await kwargs_references("dispatch_handler", {"handler": call}, "fixed_kwargs", body_root=True)

    run_in_app_context(_MANIFEST, body)


def test_a_hook_s_tool_call_on_its_tool_s_own_fields_resolves_its_tool_and_refuses_an_unstored_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def body() -> None:
        install_held_stored_files(monkeypatch, InMemoryTextStorage({"t/one": "a"}))
        stored = {"tool": "render_items", "tool_kwargs": {"items": [{"id": "t/one"}]}}
        refs = await assert_blob_references_resolve(
            RegistryReference("hook tool", "call_with"), "call_with", stored, "tool_kwargs"
        )
        assert _rows(refs) == [
            ("composed tool", "render_items", "tool", "tool_kwargs"),
            ("stored id", "t/one", "template", "tool_kwargs > tool_kwargs > items[0]"),
        ]
        missing = {"tool": "render_items", "tool_kwargs": {"items": [{"id": "t/missing"}]}}
        with pytest.raises(BadRequestError) as caught:
            await assert_blob_references_resolve(
                RegistryReference("hook tool", "call_with"), "call_with", missing, "tool_kwargs"
            )
        assert caught.value.message == (
            "stored id 't/missing' at tool_kwargs > tool_kwargs > items[0] is not a stored template"
        )

    run_in_app_context(_MANIFEST, body)
