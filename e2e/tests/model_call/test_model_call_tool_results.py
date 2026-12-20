"""What a tool's result reaches the model as: each form of media a platform tool returns, from the tool and through
a registered preset over it.

Over ``model_call_stack``, the probe ``e2e_media_result`` answers the form its argument names and the scripted model
calls it, by its own name or through a preset baking the form: an image and a file reach the model as the library's
blocks (a file led by a text block of its resource's JSON without its bytes), in the tool's order beside a text; a
resource link beside an image as a text block of its JSON with every null; structured content as a text block of its
JSON ahead of the image; an audio ends the call with its ``422``; a result marked an error reaches the model as its
whole JSON and the loop goes on; a media nested in a mapping is the tool's error from the tool, and through the preset
the conversion's text; a pydantic model and a lone resource link reach the model as their JSON.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.media_results import (
    CAPTION,
    FIRST_TEXT,
    PDF_DATA_URL,
    PNG_DATA_URL,
    SECOND_TEXT,
    STRUCTURED,
)

from ._model_call_support import (
    called,
    last_tool_message,
    refused,
    registered_preset,
    text_input,
    tool_blocks,
)

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")

_TOOL = "e2e_media_result"
_IMAGE = ("image", PNG_DATA_URL)
_FILE_RESOURCE = {
    "type": "resource",
    "resource": {"uri": "file:///report.pdf", "mimeType": "application/pdf", "_meta": None},
    "annotations": None,
    "_meta": None,
}
_LINK = {
    "name": "linked",
    "title": None,
    "uri": "https://example.com/linked",
    "description": None,
    "mimeType": None,
    "size": None,
    "icons": None,
    "annotations": None,
    "_meta": None,
    "type": "resource_link",
}

#: Each form whose result reaches the model as content blocks, from the tool and through the preset alike.
_BLOCKS: dict[str, list[Any]] = {
    "image": [_IMAGE],
    "file": [_FILE_RESOURCE, ("file", PDF_DATA_URL)],
    "image-list": [_IMAGE],
    "text-and-image": [CAPTION, _IMAGE],
    "mcp-content": [CAPTION, _IMAGE],
    "result-image": [_IMAGE],
    "structured-and-image": [STRUCTURED, _IMAGE],
    "two-texts-and-image": [FIRST_TEXT, SECOND_TEXT, _IMAGE],
    "image-and-link": [_IMAGE, _LINK],
}

#: Each form whose audio ends the call.
_AUDIO = ["audio", "audio-list", "result-audio"]

#: Each form whose result reaches the model as its JSON, from the tool and through the preset alike.
_JSON: dict[str, dict[str, Any]] = {
    "model": {"name": "width", "value": 1.5},
    "link": _LINK,
}


async def _preset(api: ApiClient, uniq: Callable[[str], str], form: str) -> str:
    return await registered_preset(api, uniq("media_preset"), _TOOL, {"form": form})


async def _called_name(api: ApiClient, uniq: Callable[[str], str], form: str, through_preset: bool) -> tuple[str, dict]:
    """The tool the model calls for ``form`` and its arguments: the probe itself, or a preset baking ``form``."""
    if through_preset:
        return await _preset(api, uniq, form), {}
    return _TOOL, {"form": form}


async def _tool_message_of(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> dict[str, Any]:
    api = stack.api()
    name, arguments = await _called_name(api, uniq, form, through_preset)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": name, "arguments": arguments}}, {"content": "read it"}])

    body = await called(api, {"input": text_input(uniq("read the result")), "tools": [name]})

    assert body["answer"] == "read it"
    assert len(llm_stub.requests) == 2
    return last_tool_message(llm_stub)


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize("form", sorted(_BLOCKS))
async def test_a_media_result_reaches_the_model_as_the_library_s_blocks(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset)

    assert tool_blocks(message) == _BLOCKS[form]


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize("form", _AUDIO)
async def test_an_audio_result_ends_the_call_with_its_422(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> None:
    api = model_call_stack.api()
    name, arguments = await _called_name(api, uniq, form, through_preset)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": name, "arguments": arguments}}, {"content": "never read"}])

    answer = await refused(api, {"input": text_input(uniq("hear it")), "tools": [name]})

    assert answer == (422, f"tool {name} answered audio, which the model call does not pass to the model")
    assert len(llm_stub.requests) == 1


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize(("form", "kind"), [("error-image", "image"), ("error-audio", "audio")])
async def test_a_result_marked_an_error_reaches_the_model_as_its_whole_json(
    model_call_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    form: str,
    kind: str,
    through_preset: bool,
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset)

    (whole,) = tool_blocks(message)
    assert whole["isError"] is True, whole
    assert [block["type"] for block in whole["content"]] == [kind]


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize("form", sorted(_JSON))
async def test_a_model_and_a_lone_resource_link_reach_the_model_as_their_json(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset)

    assert tool_blocks(message) == [_JSON[form]]


@pytest.mark.parametrize(
    ("form", "error"),
    [
        ("image-and-mapped-image", f"tool {_TOOL!r} produced a result that cannot be JSON-encoded at $[1].img"),
        ("mapped-image", f"tool {_TOOL!r} produced a result that cannot be JSON-encoded at $.img"),
        (
            "mapped-audio-content",
            f"tool {_TOOL!r} produced a result with a media content block nested at $.clip: "
            "a media content block is returned alone or as an item of a list",
        ),
        (
            "image-and-mapped-image-content",
            f"tool {_TOOL!r} produced a result with a media content block nested at $[1].thumb: "
            "a media content block is returned alone or as an item of a list",
        ),
    ],
)
async def test_a_media_nested_in_a_value_is_the_tool_s_error_and_the_loop_goes_on(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, error: str
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset=False)

    (text,) = tool_blocks(message)
    assert error in text, text


async def test_through_the_preset_an_image_beside_a_mapped_image_reaches_the_model_with_the_conversion_s_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, "image-and-mapped-image", through_preset=True)

    image, converted = tool_blocks(message)
    assert image == _IMAGE
    assert "img" in str(converted), converted


@pytest.mark.parametrize(
    ("form", "key", "blocks"), [("mapped-audio-content", "clip", 1), ("image-and-mapped-image-content", "thumb", 2)]
)
async def test_through_the_preset_a_nested_media_block_reaches_the_model_as_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, key: str, blocks: int
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset=True)

    read = tool_blocks(message)
    assert len(read) == blocks, read
    assert key in str(read[-1]), read
    assert ("image", PNG_DATA_URL) not in read[-1:]
