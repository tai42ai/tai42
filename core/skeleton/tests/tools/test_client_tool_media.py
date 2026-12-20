"""What the client-tool handle hands of a tool's result that holds a media, on both of its branches.

One tool, ``media_probe``, is called through its own handle (the function branch) and through a
registered preset over it (the transformed branch). A result holding a media block and no error is
handed as its MCP content on both; an error result as its whole envelope with its ``isError``; any
other result as the value ``run_tool`` makes of it. On the function branch a media content block
nested inside a value is refused, naming its place in the whole return. ``run_tool`` reads each
media item of a returned list or tuple as its block's JSON and refuses a media nested deeper.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pydantic_core
import pytest
from fastmcp import Client
from mcp.types import ContentBlock, TextContent
from pydantic_core import to_jsonable_python
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import ClientTool, ClientToolError
from tests.tools._client_media_fixtures import (
    CASES,
    STRUCTURED,
    audio_block,
    image,
    image_block,
    link_block,
    text_block,
)

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.run_value import ToolResultEncodingError

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", clean_server.__name__, "preset_use_admitted", "door_context", "as_the_platform"
)

_TOOL = "media_probe"
_PRESET = "media_preset"
_MANIFEST = {"tools": [{"title": "media", "module": "tests.tools._client_media_fixtures", "include": [_TOOL]}]}


def _within_handles(body: Callable[[dict[str, ClientTool]], Awaitable[Any]]) -> Any:
    """Run ``body`` over the tool's handle and its preset's, under an app context serving both."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            await app.preset_manager.register(_PRESET, _TOOL, {}, [], "The media probe, through a preset")
            handles = await app.tools.get_client_tools([_TOOL, _PRESET])
            return await body({handle.name: handle for handle in handles})

    return asyncio.run(run())


def _handed_on_both_branches(case: str) -> tuple[Any, Any]:
    async def body(handles: dict[str, ClientTool]) -> tuple[Any, Any]:
        return await handles[_TOOL].invoke({"case": case}), await handles[_PRESET].invoke({"case": case})

    return _within_handles(body)


def _run_tool_values(case: str) -> tuple[Any, Any]:
    async def body(_handles: dict[str, ClientTool]) -> tuple[Any, Any]:
        return await app.tools.run_tool(_TOOL, {"case": case}), await app.tools.run_tool(_PRESET, {"case": case})

    return _within_handles(body)


def _function_run_value(case: str) -> Any:
    async def body(_handles: dict[str, ClientTool]) -> Any:
        return await app.tools.run_tool(_TOOL, {"case": case})

    return _within_handles(body)


def _lead(text: str) -> TextContent:
    return text_block(text)


_IMAGE = image().to_image_content()

# Each case's MCP content, handed alike on both branches.
_MEDIA_CONTENT: dict[str, list[ContentBlock]] = {
    "image": [_IMAGE],
    "audio": [CASES["audio"]().to_audio_content()],
    "file": [CASES["file"]().to_resource_content()],
    "image_list": [_IMAGE],
    "audio_list": [CASES["audio"]().to_audio_content()],
    "file_list": [CASES["file"]().to_resource_content()],
    "image_beside_text": [_IMAGE, text_block("a caption")],
    "two_images": [_IMAGE, _IMAGE],
    "own_blocks": [text_block("own text"), image_block()],
    "image_beside_link": [_IMAGE, link_block()],
    "secret_beside_image": [_IMAGE, text_block('{"token":"[secret]"}')],
    "result_image": [image_block()],
    "result_audio": [audio_block()],
    "result_image_two_texts": [text_block("one"), image_block(), text_block("two")],
    "structured_image": [_lead('{"count":2}'), image_block()],
    "structured_image_other_text": [_lead('{"count":2}'), text_block("not its value"), image_block()],
    "structured_image_its_text": [text_block('{"count": 2}'), image_block()],
    "wrapped_image_its_text": [text_block("[1, 2]"), image_block()],
    "wrapped_image": [_lead("ok"), image_block()],
}


@pytest.mark.parametrize("case", list(_MEDIA_CONTENT))
def test_a_result_holding_a_media_is_handed_as_its_mcp_content_on_both_branches(case: str, preset_manager_restored):
    by_function, by_preset = _handed_on_both_branches(case)
    assert by_function == _MEDIA_CONTENT[case]
    assert by_preset == _MEDIA_CONTENT[case]


def test_a_secret_beside_an_image_is_masked_in_the_content(preset_manager_restored):
    by_function, by_preset = _handed_on_both_branches("secret_beside_image")
    for handed in (by_function, by_preset):
        assert "tok-4242-xyzzy" not in str(to_jsonable_python(handed))


@pytest.mark.parametrize(
    ("case", "value"),
    [
        ("structured_image", STRUCTURED),
        ("structured_image_its_text", STRUCTURED),
        ("wrapped_image", "ok"),
        ("wrapped_image_its_text", [1, 2]),
        ("structured_no_media", STRUCTURED),
        ("result_image_two_texts", ["one", to_jsonable_python(image_block()), "two"]),
    ],
)
def test_run_tool_reads_a_returned_tool_result_as_the_reduction(case: str, value: Any, preset_manager_restored):
    assert _run_tool_values(case) == (value, value)


def test_a_returned_image_is_read_by_run_tool_as_its_json(preset_manager_restored):
    assert _run_tool_values("result_image") == (to_jsonable_python(image_block()),) * 2


_IMAGE_JSON = to_jsonable_python(_IMAGE)


@pytest.mark.parametrize(
    ("case", "value"),
    [
        ("image_list", [_IMAGE_JSON]),
        ("two_images", [_IMAGE_JSON, _IMAGE_JSON]),
        ("text_beside_image", ["hello", _IMAGE_JSON]),
        ("image_tuple", [_IMAGE_JSON, "a caption"]),
        ("audio_list", [to_jsonable_python(CASES["audio"]().to_audio_content())]),
        ("file_list", [to_jsonable_python(CASES["file"]().to_resource_content())]),
    ],
)
def test_run_tool_reads_each_media_item_of_a_returned_list_as_its_blocks_json(
    case: str, value: Any, preset_manager_restored
):
    assert _function_run_value(case) == value


@pytest.mark.parametrize("case", ["text_beside_image", "image_tuple", "two_images", "text_beside_link"])
def test_run_tool_reads_a_list_of_texts_and_blocks_alike_directly_and_through_a_preset(
    case: str, preset_manager_restored
):
    direct, through_preset = _run_tool_values(case)
    assert through_preset == direct


def test_run_tool_keeps_a_secret_beside_an_image_wrapped(preset_manager_restored):
    image_json, mapping = _function_run_value("secret_beside_image")
    assert image_json == _IMAGE_JSON
    assert isinstance(mapping["token"], SecretValue)
    assert mapping["token"].reveal() == "tok-4242-xyzzy"


@pytest.mark.parametrize(
    ("case", "path"),
    [("image_beside_list_image", "$[1][0]"), ("image_beside_mapping_image", "$[1].img")],
)
def test_run_tool_refuses_a_media_nested_in_an_item_naming_its_place(case: str, path: str, preset_manager_restored):
    with pytest.raises(ToolResultEncodingError) as caught:
        _function_run_value(case)
    assert str(caught.value) == f"tool {_TOOL!r} produced a result that cannot be JSON-encoded at {path}"


def test_the_mcp_edge_carries_the_lead_text_beside_the_structured_content():
    async def run() -> Any:
        async with app.app_context(Manifest.model_validate(_MANIFEST)), Client(app._fast_mcp) as client:
            return await client.call_tool(_TOOL, {"case": "structured_image"})

    result = asyncio.run(run())
    assert result.content == [_lead('{"count":2}'), image_block()]
    assert result.structured_content == STRUCTURED


@pytest.mark.parametrize("case", ["structured_no_media", "model", "dataclass", "link", "mapping_link"])
def test_a_result_holding_no_media_is_handed_as_the_value_run_tool_makes(case: str, preset_manager_restored):
    by_function, by_preset = _handed_on_both_branches(case)
    run_by_function, _ = _run_tool_values(case)
    assert by_function == run_by_function
    assert by_preset == by_function


def test_a_lone_link_is_handed_as_the_json_of_the_link(preset_manager_restored):
    by_function, _ = _handed_on_both_branches("link")
    assert by_function == to_jsonable_python(link_block())


@pytest.mark.parametrize("case", ["error_image", "error_audio"])
def test_an_error_result_is_handed_as_its_whole_envelope_on_both_branches(case: str, preset_manager_restored):
    by_function, by_preset = _handed_on_both_branches(case)
    envelope = to_jsonable_python(CASES[case]().to_mcp_result())
    assert envelope["isError"] is True
    assert by_function == envelope
    assert by_preset == envelope
    assert _run_tool_values(case) == (envelope, envelope)


@pytest.mark.parametrize(
    ("case", "path"),
    [
        ("mapping_image", "$.img"),
        ("image_beside_mapping_image", "$[1].img"),
        ("image_beside_list_image", "$[1][0]"),
    ],
)
def test_a_media_nested_in_a_value_cannot_be_json_encoded_on_the_function_branch(
    case: str, path: str, preset_manager_restored
):
    async def body(handles: dict[str, ClientTool]) -> None:
        with pytest.raises(ClientToolError) as caught:
            await handles[_TOOL].invoke({"case": case})
        assert str(caught.value) == f"tool {_TOOL!r} produced a result that cannot be JSON-encoded at {path}"

    _within_handles(body)


def test_a_media_nested_beside_an_image_through_the_preset_is_its_conversions_content(preset_manager_restored):
    async def body(handles: dict[str, ClientTool]) -> Any:
        return await handles[_PRESET].invoke({"case": "image_beside_mapping_image"})

    by_preset = _within_handles(body)
    assert [type(block).__name__ for block in by_preset] == ["ImageContent", "TextContent"]
    assert by_preset[0] == _IMAGE


def _as_json(case: str) -> Any:
    return to_jsonable_python(CASES[case]())


def _as_json_text(case: str) -> str:
    return pydantic_core.to_json(CASES[case]()).decode()


@pytest.mark.parametrize(
    ("case", "path", "through_preset"),
    [
        ("mapping_audio_block", "$.clip", lambda: _as_json("mapping_audio_block")),
        ("model_image_block", "$.shot", lambda: _as_json("model_image_block")),
        ("dataclass_image_block", "$.shot", lambda: _as_json("dataclass_image_block")),
        ("list_in_list_image_block", "$[0][0]", lambda: _as_json_text("list_in_list_image_block")),
        ("mapping_text_resource", "$.note", lambda: _as_json("mapping_text_resource")),
        (
            "image_beside_mapping_image_block",
            "$[1].thumb",
            lambda: [_IMAGE, text_block(pydantic_core.to_json({"thumb": image_block()}).decode())],
        ),
    ],
)
def test_a_nested_media_content_block_is_refused_on_the_function_branch_naming_its_place(
    case: str, path: str, through_preset: Callable[[], Any], preset_manager_restored
):
    async def body(handles: dict[str, ClientTool]) -> Any:
        with pytest.raises(ClientToolError) as caught:
            await handles[_TOOL].invoke({"case": case})
        assert str(caught.value) == (
            f"tool {_TOOL!r} produced a result with a media content block nested at {path}: "
            "a media content block is returned alone or as an item of a list"
        )
        return await handles[_PRESET].invoke({"case": case})

    # Through the preset the conversion writes the nested block into a text or a value, as it does today.
    assert _within_handles(body) == through_preset()


@pytest.mark.parametrize("case", ["mapping_link", "mapping_secret_image_block"])
def test_a_nested_link_and_a_wrapped_secret_are_not_refused(case: str, preset_manager_restored):
    by_function, _ = _handed_on_both_branches(case)
    assert isinstance(by_function, dict)


def test_a_wrapped_secret_holding_an_image_block_is_masked_unopened(preset_manager_restored):
    by_function, by_preset = _handed_on_both_branches("mapping_secret_image_block")
    assert by_function == {"secret": "[secret]"}
    assert by_preset == {"secret": "[secret]"}
