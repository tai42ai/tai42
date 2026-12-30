"""A tool result is reduced to JSON once per call, by the seam, whichever door calls.

A preset's return is reduced as its tool's. A returned ``ToolResult``'s ``structured_content`` was reduced by fastmcp's
own construction of it, so ``_tool_result_value`` returns it as it is.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, ResourceLink, TextContent
from pydantic import AnyUrl
from pydantic_core import to_jsonable_python

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import run_value
from tai42_skeleton.tools.dispatch_scope import DispatchScope
from tai42_skeleton.tools.run_value import _tool_result_value

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")

_MARK = "reduce-probe"


def _payload() -> dict[str, Any]:
    return {"mark": _MARK, "rows": [{"id": i, "tags": ["a", "b"], "nested": {"n": i}} for i in range(5)]}


# -- the value equals the reduction ---------------------------------------------------------------


def test_an_unwrapped_structured_result_is_returned_as_fastmcp_reduced_it() -> None:
    result = ToolResult(structured_content=_payload())
    value = _tool_result_value(result)
    assert value == to_jsonable_python(result.structured_content)
    assert value is result.structured_content


def test_a_wrapped_result_is_unwrapped_as_fastmcp_reduced_it() -> None:
    result = ToolResult(structured_content={"result": [1, {"a": 2}]}, meta={"fastmcp": {"wrap_result": True}})
    value = _tool_result_value(result)
    assert value == [1, {"a": 2}]
    assert result.structured_content is not None
    assert value is result.structured_content["result"]


def test_a_text_only_result_is_its_text() -> None:
    assert _tool_result_value(ToolResult(content=[TextContent(type="text", text="hi")])) == "hi"
    two = ToolResult(content=[TextContent(type="text", text="a"), TextContent(type="text", text="b")])
    assert _tool_result_value(two) == ["a", "b"]


def test_a_media_result_is_its_wire_blocks() -> None:
    image = ImageContent(type="image", data="aGk=", mimeType="image/png")
    assert _tool_result_value(ToolResult(content=[image])) == to_jsonable_python(image)


def test_a_result_of_texts_and_other_blocks_is_every_block_in_its_order() -> None:
    image = ImageContent(type="image", data="aGk=", mimeType="image/png")
    texts = [TextContent(type="text", text=text) for text in ("before", "after")]
    result = ToolResult(content=[texts[0], image, texts[1]])
    assert _tool_result_value(result) == ["before", to_jsonable_python(image), "after"]


def test_a_text_beside_a_resource_link_is_both() -> None:
    link = ResourceLink(type="resource_link", uri=AnyUrl("file:///notes.txt"), name="notes")
    result = ToolResult(content=[TextContent(type="text", text="see the notes"), link])
    assert _tool_result_value(result) == ["see the notes", to_jsonable_python(link)]


def test_an_error_result_is_the_error_envelope_a_direct_call_returns() -> None:
    result = ToolResult(content=[TextContent(type="text", text="upstream down")], is_error=True)
    value = _tool_result_value(result)
    assert value == run_value.serialize_tool_result(result.to_mcp_result())
    assert value["isError"] is True
    assert value["content"][0]["text"] == "upstream down"


# -- one full-tree reduction per call -----------------------------------------------------------


class _ReductionCounter:
    """Counts the seam's own walks from the root of a probe payload."""

    def __init__(self) -> None:
        self.calls = 0
        self._walk = run_value._jsonable_keeping_secrets

    def __call__(self, value: Any, path: str, **kwargs: Any) -> Any:
        if path == "$" and isinstance(value, dict) and value.get("mark") == _MARK:
            self.calls += 1
        return self._walk(value, path, **kwargs)


@pytest.fixture
def seam_reductions(monkeypatch: pytest.MonkeyPatch) -> _ReductionCounter:
    counter = _ReductionCounter()
    monkeypatch.setattr(run_value, "_jsonable_keeping_secrets", counter)
    return counter


async def probe_payload() -> dict:
    """Return the probe payload."""
    return _payload()


def test_the_direct_path_reduces_once(seam_reductions: _ReductionCounter) -> None:
    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(probe_payload)
            return await app.tools.run_tool("probe_payload", {})

    assert asyncio.run(run()) == _payload()
    assert seam_reductions.calls == 1


def test_the_preset_path_reduces_once(seam_reductions: _ReductionCounter) -> None:
    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(probe_payload)
            await app.preset_manager.register("probe_preset", "probe_payload", {}, [], "probe preset")
            try:
                return await app.tools.run_tool("probe_preset", {})
            finally:
                await app.preset_manager.remove("probe_preset")

    assert asyncio.run(run()) == _payload()
    assert seam_reductions.calls == 1


def test_a_preset_over_a_preset_reduces_once(seam_reductions: _ReductionCounter) -> None:
    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(probe_payload)
            await app.preset_manager.register("probe_preset", "probe_payload", {}, [], "probe preset")
            await app.preset_manager.register("probe_outer", "probe_preset", {}, [], "a preset over it")
            try:
                return await app.tools.run_tool("probe_outer", {})
            finally:
                await app.preset_manager.remove("probe_outer")
                await app.preset_manager.remove("probe_preset")

    assert asyncio.run(run()) == _payload()
    assert seam_reductions.calls == 1


def test_a_nested_dispatch_reduces_once_per_level(seam_reductions: _ReductionCounter) -> None:
    async def outer() -> dict:
        """Dispatch the preset over the probe and return it with a new object of its own."""
        inner = await app.tools.run_tool("probe_preset", {})
        return {"mark": _MARK, "inner": inner}

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(probe_payload)
            app.tools.tool(force=True)(outer)
            await app.preset_manager.register("probe_preset", "probe_payload", {}, [], "probe preset")
            try:
                return await app.tools.run_tool("outer", {})
            finally:
                await app.preset_manager.remove("probe_preset")

    assert asyncio.run(run()) == {"mark": _MARK, "inner": _payload()}
    assert seam_reductions.calls == 2


def test_the_mcp_edge_reduces_once_and_its_client_reads_the_value_the_run_observed(
    monkeypatch: pytest.MonkeyPatch, seam_reductions: _ReductionCounter
) -> None:
    observed: list[Any] = []
    observe = DispatchScope.observe

    def recording(scope: DispatchScope, returned: object, value: object) -> None:
        observed.append(value)
        observe(scope, returned, value)

    monkeypatch.setattr(DispatchScope, "observe", recording)

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(probe_payload)
            async with Client(app._fast_mcp) as client:
                return await client.call_tool("probe_payload", {})

    assert asyncio.run(run()).structured_content == _payload()
    assert observed == [_payload()]
    assert seam_reductions.calls == 1
