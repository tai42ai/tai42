"""What a conversion keeps of a mounted server's tool's answer, over the tool, its presets and their extensions."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from mcp.types import CallToolResult, ContentBlock, ImageContent, TextContent
from tai42_contract.media_formats import ConversionLine

from tai42_skeleton.tools.naming import normalized_name

from .._fakes.remote_mcp_tool import SERVER_TITLE, TOOL_NAME, WireClient, bind_remote_tool, wire
from ._converting import PNG, TAKES_SOURCE, TO_PNG, TO_TEXT, Rig

#: The answer the presets and extensions stand over.
_PAGES = '{"text": "Total 12", "pages": 3}'


def _sent(*content: str | ContentBlock, structured: dict[str, Any] | None = None) -> CallToolResult:
    """A mounted tool's answer of ``content``, each string a text block."""
    blocks = [TextContent(type="text", text=item) if isinstance(item, str) else item for item in content]
    return CallToolResult(content=blocks, structuredContent=structured)


def _picture(raw: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(raw).decode(), mimeType=PNG)


@asynccontextmanager
async def _mounted(
    rig: Rig, answer: CallToolResult, *, output_schema: dict[str, Any] | None = None
) -> AsyncIterator[str]:
    """Bind a mounted server's tool that answers ``answer``, with a branch of each of two extensions; its name."""
    name = normalized_name(SERVER_TITLE, TOOL_NAME)
    rig.app._tool_binding._tool_registry.attach(name, [["acting"], ["exta"]])
    with wire(WireClient(answer)):
        bind_remote_tool(TAKES_SOURCE, output_schema)
        rig.declare(name)
        yield name


@pytest.mark.parametrize(
    ("answer", "kept"),
    [
        (_sent("4711"), "4711"),
        (_sent("1.50"), "1.50"),
        (_sent('"yes"'), '"yes"'),
        (_sent("null"), "null"),
        (_sent('{"total": 12.0}'), '{"total": 12.0}'),
        (_sent(""), ""),
        (_sent("one", "two"), "one\ntwo"),
        (_sent('{"total": 12.0}', structured={"total": 12.0}), '{"total": 12.0}'),
        (_sent("a page", _picture(b"a picture")), "a page"),
    ],
    ids=["number", "decimal", "quoted", "null", "object", "empty", "two", "beside structured", "beside a picture"],
)
async def test_a_mounted_tool_s_text_is_kept_as_it_was_sent(rig: Rig, answer: CallToolResult, kept: str) -> None:
    media_id = await rig.upload()
    async with _mounted(rig, answer):
        await rig.convert(media_id)
    assert await rig.content(media_id) == kept.encode()


async def test_a_mounted_tool_that_names_a_text_return_has_the_string_itself_kept(rig: Rig) -> None:
    wrapped = {"type": "object", "properties": {"result": {"type": "string"}}, "x-fastmcp-wrap-result": True}
    media_id = await rig.upload()
    async with _mounted(rig, _sent("4711", structured={"result": "4711"}), output_schema=wrapped):
        await rig.convert(media_id)
    assert await rig.content(media_id) == b"4711"


@pytest.mark.parametrize("beside", [[], ["a page"]], ids=["alone", "beside a text"])
async def test_a_mounted_tool_s_one_picture_is_kept_for_its_format(rig: Rig, beside: list[str]) -> None:
    media_id = await rig.upload()
    async with _mounted(rig, _sent(*beside, _picture(b"a picture"))) as tool:
        rig.declare(tool, to_format=PNG)
        await rig.convert(media_id, line=TO_PNG)
    assert await rig.content(media_id, TO_PNG) == b"a picture"


@pytest.mark.parametrize(
    ("answer", "line", "gave"),
    [
        (_sent(structured={"total": 12}), TO_TEXT, "no text"),
        (_sent(_picture(b"one"), _picture(b"two")), TO_PNG, "2 files of the format PNG image, not one"),
    ],
    ids=["structured alone", "two pictures"],
)
async def test_an_answer_with_no_one_result_for_the_format_is_the_file_s_failure(
    rig: Rig, answer: CallToolResult, line: ConversionLine, gave: str
) -> None:
    media_id = await rig.upload()
    async with _mounted(rig, answer) as tool:
        rig.declare(tool, to_format=line.to_format)
        await rig.convert(media_id, line=line)
    assert await rig.error(media_id, line) == f"the tool {tool} gave {gave}"


async def test_presets_and_extensions_that_hand_a_mounted_tool_s_answer_on_keep_the_sent_text(rig: Rig) -> None:
    async with _mounted(rig, _sent(_PAGES)) as tool:
        register = rig.app.preset_manager.register
        await register("plain", tool, {}, [["acting"]], "d")
        await register("over_branch", "plain_acting", {}, [["acting"]], "d")
        await register("mapped", tool, {}, [["acting"]], "d", output_map=".text")
        kept = {}
        names = [f"{tool}_acting", "plain", "plain_acting", "over_branch", "over_branch_acting"]
        for name in [*names, "mapped", "mapped_acting"]:
            rig.declare(name)
            media_id = await rig.upload(chr(ord("a") + len(kept)))
            await rig.convert(media_id)
            kept[name] = await rig.content(media_id)
    assert kept == {**dict.fromkeys(names, _PAGES.encode()), "mapped": b"Total 12", "mapped_acting": b"Total 12"}


async def test_an_extension_that_changes_a_mounted_tool_s_answer_gives_its_own(rig: Rig) -> None:
    async with _mounted(rig, _sent("a page")) as tool:
        register = rig.app.preset_manager.register
        await register("above", f"{tool}_exta", {}, [], "d")
        await register("beneath", tool, {}, [["exta"]], "d")
        for each, name in zip("abc", [f"{tool}_exta", "above", "beneath_exta"], strict=True):
            rig.declare(name)
            media_id = await rig.upload(each)
            await rig.convert(media_id)
            assert await rig.content(media_id) == b"a page|a", name


@pytest.mark.parametrize("output_map", [".pages", "{pages: .pages}"], ids=["number", "object"])
async def test_a_value_a_map_makes_that_is_no_text_is_the_file_s_failure(rig: Rig, output_map: str) -> None:
    media_id = await rig.upload()
    async with _mounted(rig, _sent(_PAGES)) as tool:
        await rig.app.preset_manager.register("mapped", tool, {}, [], "d", output_map=output_map)
        rig.declare("mapped")
        await rig.convert(media_id)
    assert await rig.error(media_id) == "the tool mapped gave no text"
