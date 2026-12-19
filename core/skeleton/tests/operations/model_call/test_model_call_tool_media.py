"""A picture a tool returns beside its text, carried to the model through a preset over the tool."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp.utilities.types import Image
from langchain_core.messages import ToolMessage

from ..._fakes.scripted_chat import answer, call
from ._rig import RigStores, bind_rig_stores, on_the_platform

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context")

_PICTURE = b"image-bytes"


@pytest.fixture
async def platform(preset_manager_restored: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    async with on_the_platform(monkeypatch) as app:
        yield app


async def test_a_preset_over_a_tool_that_returns_a_text_and_an_image_hands_the_model_both(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    model = stores.script(call("captioned"), answer("a cat"))

    @platform.tools.tool(force=True, name="picture")
    async def picture() -> Any:
        """A caption and its picture."""
        return ["a caption", Image(data=_PICTURE, format="png")]

    await platform.preset_manager.register("captioned", "picture", {}, [], "The picture, through a preset.")

    arguments = {"input": {"text": "what is it?"}, "tools": ["captioned"]}
    assert await platform.tools.run_tool("model_call", arguments) == "a cat"

    [line] = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert [block["type"] for block in line.content if isinstance(block, dict)] == ["text", "image"]
    text, image = line.content_blocks
    assert text.get("text") == "a caption"
    assert image.get("base64") == base64.b64encode(_PICTURE).decode("ascii")
