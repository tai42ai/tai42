"""What a mounted MCP server's media answer reaches the model as, from its tool and through a registered preset over
it, and what ``POST /api/run-tool`` answers of it.

Over ``model_call_stack``, the stack's managed MCP server is mounted under ``SESSIONS_MOUNTED_MCP_TITLE`` and its
``media`` tool answers the form its argument names: the blocks reach the model in the server's order — structured
content as a text block of its JSON ahead of them, a text resource and a ``text/plain`` blob each as a text block of
its JSON, a PNG blob as an image block and a PDF blob as a file block, each led by a text block of its resource's JSON
without its blob, an annotated image led by a text block of its JSON without its data —; an audio and an audio blob
end the call with its ``422``; an error answer reaches the model as its whole JSON and the loop goes on. Through the
tools door the image is answered as its JSON and the structured content as it is.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests.sessions import SESSIONS_MOUNTED_MCP_TITLE
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.media_results import (
    CAPTION,
    PDF_DATA_URL,
    PLAIN_BASE64,
    PLAIN_TEXT,
    PNG_BASE64,
    PNG_DATA_URL,
    STRUCTURED,
)

from ._model_call_support import called, last_tool_message, refused, registered_preset, text_input, tool_blocks

pytestmark = pytest.mark.needs("helper:llm", "setting:checkpoint:redis")

_TOOL = f"{SESSIONS_MOUNTED_MCP_TITLE}_media"
_IMAGE = ("image", PNG_DATA_URL)


def _resource(uri: str, mime: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "resource",
        "resource": {"uri": uri, "mimeType": mime, "_meta": None, **extra},
        "annotations": None,
        "_meta": None,
    }


_BLOCKS: dict[str, list[Any]] = {
    "image": [_IMAGE],
    "text-and-image": [CAPTION, _IMAGE],
    "structured-and-image": [STRUCTURED, _IMAGE],
    "structured-image-and-text": [STRUCTURED, _IMAGE, CAPTION],
    "text-resource-and-image": [_resource("file:///notes.txt", "text/plain", text=PLAIN_TEXT), _IMAGE],
    "annotated-image": [
        {
            "type": "image",
            "mimeType": "image/png",
            "annotations": {"audience": ["user"], "priority": 0.5},
            "_meta": None,
        },
        _IMAGE,
    ],
    "blob-pdf": [_resource("file:///report.pdf", "application/pdf"), ("file", PDF_DATA_URL)],
    "blob-png": [_resource("file:///pixel.png", "image/png"), _IMAGE],
    "blob-text": [_resource("file:///plain.txt", "text/plain", blob=PLAIN_BASE64)],
}


async def _tool_name(stack: TaiStack, uniq: Callable[[str], str], form: str, through_preset: bool) -> tuple[str, dict]:
    if through_preset:
        return await registered_preset(stack.api(), uniq("mounted_media"), _TOOL, {"form": form}), {}
    return _TOOL, {"form": form}


async def _tool_message_of(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> dict[str, Any]:
    name, arguments = await _tool_name(stack, uniq, form, through_preset)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": name, "arguments": arguments}}, {"content": "read it"}])

    body = await called(stack.api(), {"input": text_input(uniq("read the server's answer")), "tools": [name]})

    assert body["answer"] == "read it"
    return last_tool_message(llm_stub)


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize("form", sorted(_BLOCKS))
async def test_a_mounted_tool_s_media_reaches_the_model_in_the_server_s_order(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> None:
    message = await _tool_message_of(model_call_stack, llm_stub, uniq, form, through_preset)

    assert tool_blocks(message) == _BLOCKS[form]


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize("form", ["audio", "blob-audio"])
async def test_a_mounted_tool_s_audio_ends_the_call_with_its_422(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], form: str, through_preset: bool
) -> None:
    name, arguments = await _tool_name(model_call_stack, uniq, form, through_preset)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": name, "arguments": arguments}}, {"content": "never read"}])

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("hear it")), "tools": [name]})

    assert answer == (422, f"tool {name} answered audio, which the model call does not pass to the model")
    assert len(llm_stub.requests) == 1


@pytest.mark.parametrize("through_preset", [False, True], ids=["tool", "preset"])
@pytest.mark.parametrize(("form", "kind"), [("error-image", "image"), ("error-audio", "audio")])
async def test_a_mounted_tool_s_error_answer_reaches_the_model_as_its_whole_json(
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


async def test_through_the_tools_door_the_image_is_its_json_and_the_structured_content_as_it_is(
    model_call_stack: TaiStack,
) -> None:
    api = model_call_stack.api()

    image = await api.post("/api/run-tool", json={"tool_name": _TOOL, "arguments": {"form": "image"}})
    structured = await api.post(
        "/api/run-tool", json={"tool_name": _TOOL, "arguments": {"form": "structured-and-image"}}
    )

    assert image["kind"] == "result", image
    assert PNG_BASE64 in str(image["result"]), image
    assert (structured["kind"], structured["result"]) == ("result", STRUCTURED), structured
