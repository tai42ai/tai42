"""What of a tool's answer is a conversion's result, over a deployment tool's value and a mounted tool's sent answer."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from fastmcp.utilities.types import File, Image
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from pydantic import AnyUrl
from tai42_kit.utils.data.mcp_output_util import extract_tool_output

from tai42_skeleton.media_formats.answer import NoConversionResultError, conversion_result
from tai42_skeleton.tools.adapters.mcp_tool_to_func import SentAnswer
from tai42_skeleton.tools.run_value import tool_run_value

_TOOL = "read_page"
_TEXT = "text/plain"
_PNG = "image/png"


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def _picture(raw: bytes, mime: str = _PNG) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(raw).decode(), mimeType=mime)


def _resource(contents: TextResourceContents | BlobResourceContents) -> EmbeddedResource:
    return EmbeddedResource(type="resource", resource=contents)


_CSV = _resource(TextResourceContents(uri=AnyUrl("file:///rows.csv"), mimeType="text/csv", text="a,b"))
_PDF = _resource(
    BlobResourceContents(
        uri=AnyUrl("file:///page.pdf"), mimeType="application/pdf", blob=base64.b64encode(b"%PDF").decode()
    )
)


def _of_the_deployment(returned: Any, to_format: str = _TEXT) -> bytes:
    """The result of a tool of the deployment whose body returned ``returned``."""
    return conversion_result(_TOOL, tool_run_value(_TOOL, returned), SentAnswer(), to_format)


def _held(*content: ContentBlock, structured: dict[str, Any] | None = None) -> SentAnswer:
    """The holder after a mounted tool's answer of ``content``."""
    answer = CallToolResult(content=list(content), structuredContent=structured)
    return SentAnswer(content=answer.content, value=extract_tool_output(answer))


def _of_a_mounted_tool(sent: SentAnswer, to_format: str = _TEXT) -> bytes:
    """The result where nothing changed the answer on its way."""
    return conversion_result(_TOOL, tool_run_value(_TOOL, sent.value), sent, to_format)


@pytest.mark.parametrize(
    ("returned", "text"),
    [
        ("Total 12", "Total 12"),
        ("", ""),
        ("1.50", "1.50"),
        (["first", "second"], "first\nsecond"),
        (["first", Image(data=b"png", format="png"), "second"], "first\nsecond"),
        (_text("Total 12"), "Total 12"),
        (File(data=b"Total 12", format="plain"), "Total 12"),
    ],
    ids=["text", "empty", "number", "list", "beside a picture", "text block", "text resource"],
)
def test_the_texts_of_a_deployment_tool(returned: Any, text: str):
    assert _of_the_deployment(returned) == text.encode()


@pytest.mark.parametrize(
    "returned",
    [None, [], 12, True, {"total": 12}, ["first", 2], Image(data=b"png", format="png")],
    ids=["nothing", "empty list", "number", "bool", "object", "number among texts", "picture"],
)
def test_an_answer_without_a_text_is_no_result_for_text(returned: Any):
    with pytest.raises(NoConversionResultError, match=r"^the tool read_page gave no text$"):
        _of_the_deployment(returned)


@pytest.mark.parametrize("text", ["4711", "1.50", '"yes"', "null", "NaN", '{"total": 12.0}', "[1, 2]", " 7\n", ""])
def test_a_mounted_tools_text_is_kept_as_sent(text: str):
    assert _of_a_mounted_tool(_held(_text(text))) == text.encode()


@pytest.mark.parametrize(
    ("sent", "text"),
    [
        (_held(_text("1.50"), _text("second")), "1.50\nsecond"),
        (_held(_text('{"total": 12.0}'), structured={"total": 12}), '{"total": 12.0}'),
        (_held(_text("Total 12"), _picture(b"png")), "Total 12"),
        (_held(_text("Total 12"), _picture(b"png"), structured={"total": 12}), "Total 12"),
        (_held(_text("rows"), _CSV), "rows\na,b"),
        (SentAnswer(content=[_text("1.50")], value="1.50"), "1.50"),
    ],
    ids=["two", "beside data", "beside a picture", "beside both", "text resource", "stated as a string"],
)
def test_the_texts_a_mounted_tool_sent(sent: SentAnswer, text: str):
    assert _of_a_mounted_tool(sent) == text.encode()


def test_structured_content_no_text_stands_beside_is_no_result():
    with pytest.raises(NoConversionResultError, match="gave no text"):
        _of_a_mounted_tool(_held(structured={"text": "Total 12"}))


@pytest.mark.parametrize(
    ("sent_text", "changed", "text"),
    [('{"text": "Total 12", "pages": 3}', "Total 12", "Total 12"), ("1.50", ["1.5", "EUR"], "1.5\nEUR")],
    ids=["a member", "a list"],
)
def test_a_changed_value_is_the_answer(sent_text: str, changed: Any, text: str):
    assert conversion_result(_TOOL, changed, _held(_text(sent_text)), _TEXT) == text.encode()


@pytest.mark.parametrize(
    ("sent_text", "changed"),
    [
        ("1", True),
        ("1", 1.0),
        ("1.0", 1),
        ("0", False),
        ('{"pages": 1}', {"pages": True}),
        ("[1, 2]", [1, 2.0]),
        ('{"text": "Total 12", "pages": 3}', {"text": "Total 12"}),
        ("NaN", 1.0),
    ],
)
def test_a_number_or_an_object_made_of_the_answer_is_never_the_sent_text(sent_text: str, changed: Any):
    with pytest.raises(NoConversionResultError, match="gave no text"):
        conversion_result(_TOOL, changed, _held(_text(sent_text)), _TEXT)


def test_a_text_made_of_an_answer_no_run_can_hold_is_the_answer():
    sent = _held(_text('{"text": "Total 12", "mark": "\\ud83d"}'))

    assert conversion_result(_TOOL, "Total 12", sent, _TEXT) == b"Total 12"


@pytest.mark.parametrize(
    ("sent", "to_format", "content"),
    [
        (_held(_picture(b"png")), _PNG, b"png"),
        (_held(_text("a page"), _picture(b"png"), _picture(b"jpg", "image/jpeg")), _PNG, b"png"),
        (_held(_picture(b"png"), structured={"pages": 1}), _PNG, b"png"),
        (
            _held(AudioContent(type="audio", data=base64.b64encode(b"ogg").decode(), mimeType="audio/ogg")),
            "audio/ogg",
            b"ogg",
        ),
        (_held(_PDF), "application/pdf", b"%PDF"),
        (_held(_CSV), "text/csv", b"a,b"),
    ],
    ids=["picture", "beside others", "beside data", "sound", "resource", "text resource"],
)
def test_the_one_file_of_the_type_a_mounted_tool_sent(sent: SentAnswer, to_format: str, content: bytes):
    assert _of_a_mounted_tool(sent, to_format) == content


@pytest.mark.parametrize(
    ("returned", "to_format", "content"),
    [
        (Image(data=b"png", format="png"), _PNG, b"png"),
        (["a page", Image(data=b"png", format="png")], _PNG, b"png"),
        (File(data=b"%PDF", format="pdf"), "application/pdf", b"%PDF"),
        (_CSV, "text/csv", b"a,b"),
    ],
    ids=["picture", "beside a text", "resource", "text resource"],
)
def test_the_one_file_of_the_type_a_deployment_tool_gave(returned: Any, to_format: str, content: bytes):
    assert _of_the_deployment(returned, to_format) == content


@pytest.mark.parametrize(
    ("content", "words"),
    [
        ([_text("a page")], "the tool read_page gave no file of the format PNG image"),
        ([_picture(b"jpg", "image/jpeg")], "the tool read_page gave no file of the format PNG image"),
        ([_picture(b"one"), _picture(b"two")], "the tool read_page gave 2 files of the format PNG image, not one"),
        (
            [ImageContent(type="image", data="not base64", mimeType=_PNG)],
            "the tool read_page gave a file that is not valid base64",
        ),
    ],
    ids=["text", "another type", "two", "not base64"],
)
def test_an_answer_without_exactly_one_readable_file_of_the_type_is_no_result(content: list[ContentBlock], words: str):
    with pytest.raises(NoConversionResultError) as refused:
        _of_a_mounted_tool(_held(*content), _PNG)
    assert str(refused.value) == words
