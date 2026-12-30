"""mcp_output_util: pure reduction of an MCP tool response to a plain value."""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tai42_kit.utils.data.mcp_output_util import (
    extract_tool_error,
    extract_tool_output,
    failed_result,
    tool_has_error,
)


def test_tool_has_error_dict_camel_and_snake():
    assert tool_has_error({"isError": True}) is True
    assert tool_has_error({"is_error": True}) is True
    assert tool_has_error({}) is False


def test_tool_has_error_object_attr():
    assert tool_has_error(SimpleNamespace(isError=True)) is True
    assert tool_has_error(SimpleNamespace(is_error=False, isError=False)) is False


def test_a_failed_calls_json_is_read_back_as_the_result_it_was():
    from mcp.types import CallToolResult, TextContent
    from pydantic_core import to_jsonable_python

    failed = CallToolResult(
        content=[TextContent(type="text", text="no such page")], isError=True, _meta={"trace": "t-1"}
    )

    assert failed_result(to_jsonable_python(failed)) == failed


@pytest.mark.parametrize(
    "value",
    [
        "text",
        None,
        [{"isError": True}],
        {"isError": True},
        {"isError": True, "content": "a page's text"},
        {"isError": False, "content": []},
    ],
)
def test_a_tools_own_data_is_no_failure(value):
    assert failed_result(value) is None


def test_extract_tool_error_from_dict_content():
    resp = {"content": [{"text": "boom"}]}
    assert extract_tool_error(resp) == "boom"


def test_extract_tool_error_from_object_with_text():
    item = SimpleNamespace(text="kaboom")
    assert extract_tool_error({"content": [item]}) == "kaboom"


def test_extract_tool_error_from_plain_string_item():
    assert extract_tool_error({"content": ["just text"]}) == "just text"


def test_extract_tool_error_default_when_empty():
    assert extract_tool_error({"content": []}) == "Unknown error"
    assert extract_tool_error({}) == "Unknown error"


def test_extract_output_error_returned_unchanged():
    resp = {"isError": True, "content": [{"text": "nope"}]}
    assert extract_tool_output(resp) is resp


def test_extract_output_prefers_structured_content():
    resp = {"structuredContent": {"answer": 42}, "content": [{"text": "ignored"}]}
    assert extract_tool_output(resp) == {"answer": 42}


def test_extract_output_string_content_passthrough():
    assert extract_tool_output({"content": "plain"}) == "plain"


def test_extract_output_none_content():
    assert extract_tool_output({"content": None}) is None


def test_extract_output_single_item_json_parsed():
    # One JSON text item (a TextContent-like object) -> the parsed object, not a
    # one-element list.
    item = SimpleNamespace(type="text", text=json.dumps({"k": "v"}))
    assert extract_tool_output({"content": [item]}) == {"k": "v"}


def test_extract_output_single_non_json_item_kept_as_string():
    item = SimpleNamespace(type="text", text="hello world")
    assert extract_tool_output({"content": [item]}) == "hello world"


def test_extract_output_multiple_items_returns_list():
    items = [
        SimpleNamespace(type="text", text=json.dumps({"a": 1})),
        SimpleNamespace(type="text", text="raw"),
    ]
    out = extract_tool_output({"content": items})
    assert out == [{"a": 1}, "raw"]


def test_extract_output_tuple_content():
    item = SimpleNamespace(type="text", text="42")
    # JSON-parses the numeric text -> int 42.
    assert extract_tool_output({"content": (item,)}) == 42


def test_extract_output_dict_content_returned_as_is():
    # Content that is neither None/str nor a list/tuple (here a dict) falls
    # through unchanged.
    content = {"raw": "value"}
    assert extract_tool_output({"content": content}) is content


def _count_json_loads(monkeypatch) -> list[int]:
    from tai42_kit.utils.data import mcp_output_util

    count = [0]
    original = json.loads

    def _counting(*args, **kwargs):
        count[0] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(mcp_output_util.json, "loads", _counting)
    return count


def test_a_structured_result_is_returned_as_is_with_no_parse(monkeypatch):
    from mcp.types import CallToolResult, TextContent

    structured = {"rows": [{"id": i, "label": f"row-{i}"} for i in range(500)]}
    response = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(structured))],
        structuredContent=structured,
    )
    count = _count_json_loads(monkeypatch)

    assert extract_tool_output(response) is response.structuredContent
    assert count[0] == 0


def test_a_text_only_result_is_parsed_once_per_block(monkeypatch):
    from mcp.types import CallToolResult, TextContent

    blocks = [json.dumps({"part": i}) for i in range(3)]
    response = CallToolResult(content=[TextContent(type="text", text=text) for text in blocks])
    count = _count_json_loads(monkeypatch)

    assert extract_tool_output(response) == [{"part": 0}, {"part": 1}, {"part": 2}]
    assert count[0] == 3


# -- a server's answer holding blocks other than text ------------------------------------------

_IMAGE = {"type": "image", "data": "aW1n", "mimeType": "image/png"}
_AUDIO = {"type": "audio", "data": "YXVk", "mimeType": "audio/wav"}
_LINK = {"type": "resource_link", "uri": "file:///notes.txt", "name": "notes"}


def _answer(*blocks: dict, structured: dict | None = None, is_error: bool = False):
    from mcp.types import CallToolResult

    return CallToolResult.model_validate(
        {"content": list(blocks), "structuredContent": structured, "isError": is_error}
    )


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def test_an_image_answer_is_the_image_block_itself():
    from mcp.types import ImageContent

    answer = _answer(_IMAGE)
    assert extract_tool_output(answer) is answer.content[0]
    assert isinstance(answer.content[0], ImageContent)


def test_a_text_beside_an_audio_is_the_parsed_text_and_the_audio_block():
    from mcp.types import AudioContent

    answer = _answer(_text('{"caption": "hi"}'), _AUDIO)
    out = extract_tool_output(answer)
    assert out == [{"caption": "hi"}, answer.content[1]]
    assert isinstance(out[1], AudioContent)


def test_a_resource_link_answer_is_the_link_block_itself():
    from mcp.types import ResourceLink

    answer = _answer(_LINK)
    out = extract_tool_output(answer)
    assert isinstance(out, ResourceLink)
    assert out is answer.content[0]


def test_structured_content_alone_is_returned_unparsed():
    structured = {"rows": [1, 2]}
    answer = _answer(structured=structured)
    assert extract_tool_output(answer) is answer.structuredContent


def test_structured_content_beside_an_image_is_the_answer_whole_as_a_tool_result():
    from fastmcp.tools.base import ToolResult

    answer = _answer(_text('{"n": 1}'), _IMAGE, structured={"n": 1})
    out = extract_tool_output(answer)
    assert isinstance(out, ToolResult)
    assert out.content == answer.content
    assert out.structured_content == {"n": 1}
    assert out.meta is None
    assert out.is_error is False


@pytest.mark.parametrize("blocks", [(_text("boom"),), (_text("boom"), _IMAGE), (_text("boom"), _AUDIO)])
def test_an_error_answer_is_returned_whole(blocks):
    answer = _answer(*blocks, is_error=True)
    assert extract_tool_output(answer) is answer


def test_the_package_imports_without_the_mcp_stack() -> None:
    child = "import sys, tai42_kit.utils.data; assert not {'mcp', 'fastmcp'} & sys.modules.keys()"
    result = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("text", ["  - a: 1\n    b: 2\n", "7" * 5000, "", " \n", "[" * 200_000], ids=str.__len__)
def test_a_text_that_is_not_readable_as_json_is_returned_as_the_tool_sent_it(text: str) -> None:
    assert extract_tool_output(_answer(_text(text))) == text


def test_a_json_text_is_read_past_the_blanks_around_it():
    assert extract_tool_output(_answer(_text(' {"a": 1}\n'))) == {"a": 1}
