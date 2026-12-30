"""What the model reads of a tool's list: a picture the result holds as an image, any other data as its JSON text."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp.utilities.types import Image
from langchain_core.messages import ToolMessage
from pydantic_core import to_jsonable_python

from ..._fakes.scripted_chat import answer, call
from ._rig import RigStores, bind_rig_stores, on_the_platform

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "door_context")

_PICTURE = b"image-bytes"


def _image() -> Image:
    return Image(data=_PICTURE, format="png")


@pytest.fixture
async def platform(preset_manager_restored: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    async with on_the_platform(monkeypatch) as app:
        yield app


async def _read_by_the_model(platform: Any, monkeypatch: pytest.MonkeyPatch, tool: str) -> ToolMessage:
    """The tool message the model reads once it called ``tool``."""
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    model = stores.script(call(tool), answer("seen"))
    arguments = {"input": {"text": "what is it?"}, "tools": [tool]}
    assert await platform.tools.run_tool("model_call", arguments) == "seen"
    [line] = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    return line


def _serve(platform: Any, value: Any) -> None:
    """Serve ``source``, a tool that returns ``value``."""

    @platform.tools.tool(force=True, name="source")
    async def source() -> Any:
        """The value of the test."""
        return value


async def test_a_preset_over_a_tool_that_returns_a_text_and_an_image_hands_the_model_both(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(platform, ["a caption", _image()])
    await platform.preset_manager.register("shown", "source", {}, [], "The source, through a preset.")

    line = await _read_by_the_model(platform, monkeypatch, "shown")

    assert [block["type"] for block in line.content if isinstance(block, dict)] == ["text", "image"]
    text, image = line.content_blocks
    assert text.get("text") == "a caption"
    assert image.get("base64") == base64.b64encode(_PICTURE).decode("ascii")


@pytest.mark.parametrize("captioned", [True, False], ids=["a text and an image", "two images"])
async def test_a_mapped_value_that_keeps_an_images_json_reaches_the_model_as_json_text(
    platform: Any, monkeypatch: pytest.MonkeyPatch, captioned: bool
) -> None:
    first = "a caption" if captioned else _image()
    _serve(platform, [first, _image()])
    await platform.preset_manager.register("shown", "source", {}, [], "The source, mapped.", output_map=".")

    line = await _read_by_the_model(platform, monkeypatch, "shown")

    image_json = to_jsonable_python(_image().to_image_content())
    assert line.content == json.dumps(["a caption" if captioned else image_json, image_json])


async def test_a_tools_own_data_typed_as_a_message_block_reaches_the_model_as_json_text(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(platform, [{"type": "file", "id": 7}])

    line = await _read_by_the_model(platform, monkeypatch, "source")

    assert line.content == '[{"type": "file", "id": 7}]'
