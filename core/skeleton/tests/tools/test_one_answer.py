"""A tool has one answer: by every door, called directly, through a preset, and through a branch over either.

``run_tool`` hands the run's value, the client-tool handle that value or a media's MCP content, and the MCP edge the
value on the wire, a media return as its content block.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import fastmcp
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import TextContent
from pydantic_core import to_jsonable_python
from tai42_contract.doors.errors import MissingDoorContextError
from tai42_contract.interactions import RunEnd
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.tools import ClientToolError
from tests.tools._answer_cases import BLOCK, FAILED, NO_FILE, RATE_LIMITED, RUNS, TIMED_OUT, nested, nested_lists

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs.recorded_values import row_json
from tai42_skeleton.tools.run_value import ToolResultEncodingError
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import clean_server
from .conftest import client_tool_handle

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
    "sleeps",
)

_TOOL = "answer_probe"
_PRESET = "answer_preset"
_NAMED = "named_probe"
_SELF_CALLING = "self_calling_probe"
_WAYS = [_TOOL, _PRESET, f"{_TOOL}_exta", f"{_PRESET}_exta"]
_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "answers",
            "module": "tests.tools._answer_fixtures",
            "extensions": {_TOOL: [["exta"]], _NAMED: [["exta"]]},
        }
    ],
}
_BLOCK_JSON = to_jsonable_python(BLOCK)


def _around(value: Any) -> Any:
    """``value`` inside 200 mappings, each holding the next under ``k``."""
    for _ in range(200):
        value = {"k": value}
    return value


@pytest.fixture(autouse=True)
def _runs_cleared() -> None:
    RUNS.clear()


def _served(body: Callable[[], Awaitable[Any]], **preset: Any) -> Any:
    """Run ``body`` with the probe, a preset over it and a branch over each served."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            await app.preset_manager.register(_PRESET, _TOOL, {}, [["exta"]], "d", **preset)
            return await body()

    return asyncio.run(run())


async def _run_tool(name: str, case: str) -> Any:
    return await app.tools.run_tool(name, {"case": case})


async def _handle(name: str, case: str) -> Any:
    return await (await client_tool_handle(name)).invoke({"case": case})


async def _edge(name: str, case: str) -> Any:
    async with Client(app._fast_mcp) as client:
        return await client.call_tool(name, {"case": case}, raise_on_error=False)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("case", "value"),
    [
        ("text_bytes", "aGk="),
        ("bytes", "/w=="),
        ("nested_bytes", {"raw": "/w==", "text": ["aGk=", "hi"], "a2V5": 1, "/w==": 2, "3": "three"}),
        ("text_bytes_in_a_mapping", {"raw": "aGk="}),
        ("text_bytes_in_a_list", ["hi", "aGk="]),
        ("text_bytes_in_a_tuple", ["aGk=", ["hi", "aGk="]]),
        ("text_bytes_in_a_key", {"aGk=": 1}),
        ("text_bytes_in_a_model", {"raw": "hi"}),
        ("bytes_in_a_base64_model", {"raw": "-_8="}),
        ("deep_254", nested(254)),
        ("deep_254_across_a_model", _around({"img": nested(53)})),
        ("text_bytes_in_a_set", ["aGk="]),
        ("bytes_in_a_set", ["/w=="]),
        ("image_in_a_model", {"img": _BLOCK_JSON}),
        ("image_in_a_dataclass", {"img": _BLOCK_JSON}),
        ("image_in_a_set", [_BLOCK_JSON]),
        ("image_in_a_mapping", {"img": _BLOCK_JSON}),
        ("image_in_an_inner_list", [[_BLOCK_JSON]]),
        ("block_in_a_mapping", {"clip": _BLOCK_JSON, "n": 1}),
        ("generator", [1, 2]),
        ("generators_inside", {"a": ["aGk=", 2], "b": [[1, 2]]}),
        ("async_generator", [1, 2]),
    ],
)
def test_an_answer_with_a_json_form_is_that_form_at_every_door(way: str, case: str, value: Any) -> None:
    async def body() -> None:
        assert await _run_tool(way, case) == value
        assert await _handle(way, case) == value
        wired = await _edge(way, case)
        assert wired.is_error is False
        [text] = wired.content
        assert (text.text if isinstance(value, str) else json.loads(text.text)) == value
        assert wired.structured_content == (value if isinstance(value, dict) else None)

    _served(body)
    assert [case] * 3 == RUNS


def test_bytes_are_the_standard_base64_of_themselves() -> None:
    async def body() -> None:
        assert base64.b64decode(await _run_tool(_TOOL, "bytes"), validate=True) == b"\xff"

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_media_returned_beside_a_value_is_its_block_and_one_inside_the_value_is_its_json(way: str) -> None:
    beside = {"img": _BLOCK_JSON}

    async def body() -> None:
        assert await _run_tool(way, "image_beside_a_mapping") == [_BLOCK_JSON, beside]
        for content in (
            await _handle(way, "image_beside_a_mapping"),
            (await _edge(way, "image_beside_a_mapping")).content,
        ):
            picture, text = content
            assert picture == BLOCK
            assert json.loads(text.text) == beside

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_returned_media_is_its_content_block_to_a_model_and_a_client(way: str) -> None:
    async def body() -> None:
        assert await _run_tool(way, "image") == _BLOCK_JSON
        assert await _handle(way, "image") == [BLOCK]
        assert (await _edge(way, "image")).content == [BLOCK]

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("case", "place"),
    [
        ("opaque", "$.o"),
        ("surrogate", "$.k"),
        ("bytes_in_a_model", "$.m"),
        ("list_holding_itself", "$[0]"),
        ("mapping_holding_itself", "$.self"),
        ("cycle_below", "$.a.b"),
        ("deep_255", "$" + ".k" * 254),
        ("cycle_in_a_model", "$.m"),
        ("deep_in_a_model", "$.m"),
        ("deep_across_a_model", "$" + ".k" * 200),
        ("secret_cycle", "$.s[0]"),
        ("secret_deep", "$.s" + ".k" * 253),
        ("bytes_in_a_model_in_a_secret", "$.s"),
    ],
)
def test_an_answer_json_cannot_write_is_refused_once_by_its_place_at_every_door(
    way: str, case: str, place: str
) -> None:
    async def body() -> None:
        with pytest.raises(ToolResultEncodingError) as raised:
            await _run_tool(way, case)
        assert raised.value.json_path == place
        refusal = str(raised.value)
        if raised.value.tool_name != way:
            refusal = f"Error calling tool {way!r}: {refusal}"
        with pytest.raises(ClientToolError) as handed:
            await _handle(way, case)
        wired = await _edge(way, case)
        assert (str(handed.value), wired.is_error, wired.content[0].text) == (refusal, True, refusal)

    _served(body)
    assert [case] * 3 == RUNS


@pytest.mark.parametrize("way", _WAYS)
def test_a_failed_calls_result_keeps_its_error_flag_at_every_door(way: str) -> None:
    envelope = to_jsonable_python(FAILED)

    async def body() -> None:
        assert await _run_tool(way, "failed") == envelope
        assert await _handle(way, "failed") == envelope
        wired = await _edge(way, "failed")
        assert (wired.is_error, wired.content) == (True, FAILED.content)

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_run_ends_answer_is_its_result_on_the_wire(way: str) -> None:
    async def body() -> None:
        assert await _run_tool(way, "run_end") == RunEnd(run_delivery_id="rd-1", result={"k": "v"})
        assert (await _edge(way, "run_end")).structured_content == {"k": "v"}

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_media_in_a_run_ends_result_is_its_json_on_the_wire(way: str) -> None:
    value = {"img": _BLOCK_JSON}

    async def body() -> None:
        assert await _run_tool(way, "run_end_with_an_image") == RunEnd(run_delivery_id="rd-1", result=value)
        wired = await _edge(way, "run_end_with_an_image")
        assert (wired.structured_content, json.loads(wired.content[0].text)) == (value, value)

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_generators_media_is_its_content_block_to_a_model_and_a_client(way: str) -> None:
    content = [BLOCK, TextContent(type="text", text="t")]

    async def body() -> None:
        assert await _run_tool(way, "image_generator") == [_BLOCK_JSON, "t"]
        assert await _handle(way, "image_generator") == content
        assert (await _edge(way, "image_generator")).content == content

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_a_secret_beside_a_media_is_masked_to_a_model_and_revealed_to_a_client(way: str) -> None:
    async def body() -> None:
        _, beside = await _run_tool(way, "image_beside_a_secret")
        assert beside["token"].reveal() == "tok-x"
        for content, token in (
            (await _handle(way, "image_beside_a_secret"), SECRET_PLACEHOLDER),
            ((await _edge(way, "image_beside_a_secret")).content, "tok-x"),
        ):
            picture, text = content
            assert picture == BLOCK
            assert json.loads(text.text) == {"token": token, "img": _BLOCK_JSON, "raw": "/w=="}

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("case", "content"),
    [("secret_text_bytes", "aGk="), ("secret_bytes", "/w=="), ("secret_image", _BLOCK_JSON), ("secret_plain", "plain")],
)
def test_a_secrets_content_is_its_json_revealed_to_a_client_and_masked_to_a_model(
    way: str, case: str, content: Any
) -> None:
    async def body() -> None:
        value = await _run_tool(way, case)
        assert value["s"].reveal() == content
        assert json.loads(row_json(value).encoded) == {"s": SECRET_PLACEHOLDER}
        assert await _handle(way, case) == {"s": SECRET_PLACEHOLDER}
        wired = await _edge(way, case)
        [text] = wired.content
        assert isinstance(text, TextContent)
        assert (wired.structured_content, json.loads(text.text)) == ({"s": content}, {"s": content})

    _served(body)


@pytest.mark.parametrize("way", ["deep_list_probe", "deep_list_preset"])
def test_a_list_as_deep_as_the_bound_is_answered_in_process_and_fails_the_wires_wrap_as_its_conversion(
    way: str,
) -> None:
    async def body() -> None:
        await app.preset_manager.register("deep_list_preset", "deep_list_probe", {}, [], "d")
        assert await app.tools.run_tool(way, {"levels": 254}) == nested_lists(254)
        assert await (await client_tool_handle(way)).invoke({"levels": 254}) == nested_lists(254)
        async with Client(app._fast_mcp) as client:
            refused = await client.call_tool(way, {"levels": 254}, raise_on_error=False)
            answered = await client.call_tool(way, {"levels": 253}, raise_on_error=False)
        [told] = refused.content
        assert isinstance(told, TextContent)
        failure = f"Error calling tool {way!r}: Maximum serialization depth exceeded"
        assert (refused.is_error, told.text) == (True, failure)
        assert (answered.is_error, answered.structured_content) == (False, {"result": nested_lists(253)})

    _served(body)


@pytest.mark.parametrize("way", ["deep_mapping_probe", _TOOL])
def test_a_mapping_as_deep_as_the_bound_is_answered_at_every_door(way: str) -> None:
    arguments = {"levels": 254} if way == "deep_mapping_probe" else {"case": "deep_254"}

    async def body() -> None:
        assert await app.tools.run_tool(way, arguments) == nested(254)
        assert await (await client_tool_handle(way)).invoke(arguments) == nested(254)
        async with Client(app._fast_mcp) as client:
            wired = await client.call_tool(way, arguments, raise_on_error=False)
        assert (wired.is_error, wired.structured_content) == (False, nested(254))

    _served(body)


@pytest.mark.parametrize("way", [_NAMED, f"{_NAMED}_exta", "named_preset", "named_preset_exta"])
def test_a_models_fields_have_the_names_its_schema_shows_at_every_door(way: str) -> None:
    async def body() -> None:
        await app.preset_manager.register("named_preset", _NAMED, {}, [["exta"]], "d")
        async with Client(app._fast_mcp) as client:
            [schema] = [tool.outputSchema for tool in await client.list_tools() if tool.name == way]
            assert schema is None or list(schema["properties"]) == ["count"]
            assert (await client.call_tool(way, {})).structured_content == {"count": 1}
        assert await app.tools.run_tool(way, {}) == {"count": 1}
        assert await (await client_tool_handle(way)).invoke({}) == {"count": 1}

    _served(body)


@pytest.mark.parametrize(
    ("way", "advertised", "answer"),
    [("raw_probe", "binary", "hi"), ("encoded_probe", "base64url", "-_8=")],
)
def test_a_models_bytes_are_written_as_the_schema_it_advertises_says(way: str, advertised: str, answer: str) -> None:
    async def body() -> None:
        async with Client(app._fast_mcp) as client:
            [schema] = [tool.outputSchema for tool in await client.list_tools() if tool.name == way]
            wired = await client.call_tool(way, {})
        assert schema is not None
        assert schema["properties"]["raw"] == {"format": advertised, "type": "string"}
        assert wired.structured_content == {"raw": answer}
        assert await app.tools.run_tool(way, {}) == {"raw": answer}

    _served(body)


def test_an_enum_of_bytes_answers_the_value_its_schema_lists_at_every_door() -> None:
    async def body() -> None:
        assert await app.tools.run_tool("spelled_probe", {}) == "hi"
        assert await (await client_tool_handle("spelled_probe")).invoke({}) == "hi"
        async with Client(app._fast_mcp) as client:
            wired = await client.call_tool("spelled_probe", {}, raise_on_error=False)
        assert (wired.is_error, wired.structured_content) == (False, {"result": "hi"})

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
def test_refused_arguments_are_told_once_and_are_no_failure_of_the_body(
    way: str, caplog: pytest.LogCaptureFixture
) -> None:
    given = {"case": "text", "zz": 1}
    refusal = f"Error calling tool {way!r}: invalid arguments: unknown field zz"

    async def body() -> None:
        with pytest.raises(ToolArgumentsRefusedError) as raised:
            await app.tools.run_tool(way, given)
        with pytest.raises(ClientToolError) as handed:
            await (await client_tool_handle(way)).invoke(given)
        caplog.clear()
        async with Client(app._fast_mcp) as client:
            [told] = (await client.call_tool(way, given, raise_on_error=False)).content
            assert isinstance(told, TextContent)
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
        assert (str(raised.value), str(handed.value), told.text) == (refusal,) * 3

    _served(body)
    assert RUNS == []


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("case", "text"),
    [
        ("boom", "boom"),
        ("rate_limited", RATE_LIMITED),
        ("timed_out", TIMED_OUT),
        ("not_found", "the page is gone"),
        ("door_error", "a write ran under no door context"),
    ],
)
def test_a_bodys_failure_is_framed_alike_for_a_model_and_a_client(way: str, case: str, text: str) -> None:
    async def body() -> None:
        with pytest.raises(ClientToolError) as handed:
            await _handle(way, case)
        wired = await _edge(way, case)
        framed = f"Error calling tool {way!r}: {text}"
        assert (str(handed.value), wired.is_error, wired.content[0].text) == (framed, True, framed)

    _served(body)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("case", "error", "text"),
    [
        ("generator_raising_a_value_error", ValueError, "own"),
        ("generator_raising_a_key_error", KeyError, "'own'"),
        ("generator_raising_a_door_error", MissingDoorContextError, "a write ran under no door context"),
        ("image_with_no_file", FileNotFoundError, f"[Errno 2] No such file or directory: '{NO_FILE}'"),
    ],
)
def test_a_failure_met_making_the_answer_is_the_tools_own_at_every_door(
    way: str, case: str, error: type[Exception], text: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def body() -> None:
        with pytest.raises(error) as raised:
            await _run_tool(way, case)
        assert str(raised.value) == text
        caplog.clear()
        with pytest.raises(ClientToolError) as handed:
            await _handle(way, case)
        wired = await _edge(way, case)
        framed = f"Error calling tool {way!r}: {text}"
        assert (str(handed.value), wired.is_error, wired.content[0].text) == (framed, True, framed)
        logged = [(record.levelno, record.exc_info[0]) for record in caplog.records if record.exc_info]
        assert logged == [(logging.WARNING, error), (logging.ERROR, error)]

    _served(body)
    assert [case] * 3 == RUNS


def test_a_refusal_naming_the_tool_its_body_met_is_told_alike_for_a_model_and_a_client() -> None:
    refusal = f"tool {_SELF_CALLING!r} produced a result that cannot be JSON-encoded at $.k"

    async def body() -> None:
        with pytest.raises(ClientToolError) as handed:
            await (await client_tool_handle(_SELF_CALLING)).invoke({})
        async with Client(app._fast_mcp) as client:
            wired = await client.call_tool(_SELF_CALLING, {}, raise_on_error=False)
        [told] = wired.content
        assert isinstance(told, TextContent)
        assert (str(handed.value), wired.is_error, told.text) == (refusal, True, refusal)

    _served(body)


def test_masked_error_details_leave_the_tools_name_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fastmcp.settings, "mask_error_details", True)

    async def body() -> None:
        with pytest.raises(ClientToolError) as handed:
            await _handle(_TOOL, "boom")
        wired = await _edge(_TOOL, "boom")
        assert str(handed.value) == wired.content[0].text == f"Error calling tool {_TOOL!r}"

    _served(body)


@pytest.mark.parametrize(("door", "level"), [(_handle, logging.WARNING), (_edge, logging.ERROR)])
def test_a_framed_failure_is_logged_once_with_its_traceback(
    door: Callable[[str, str], Awaitable[Any]], level: int, caplog: pytest.LogCaptureFixture
) -> None:
    async def body() -> None:
        with contextlib.suppress(ClientToolError):
            await door(_TOOL, "boom")

    _served(body)
    [record] = [record for record in caplog.records if record.exc_info and str(record.exc_info[1]) == "boom"]
    assert (record.levelno, record.name.partition(".")[0]) == (level, "tai42_skeleton")


@pytest.mark.parametrize("way", [_PRESET, f"{_PRESET}_exta"])
def test_an_output_maps_value_is_the_answer_at_every_door(way: str) -> None:
    async def body() -> None:
        assert await _run_tool(way, "block_in_a_mapping") == 1
        assert await _handle(way, "block_in_a_mapping") == 1
        wired = await _edge(way, "block_in_a_mapping")
        assert (wired.content, wired.structured_content) == ([TextContent(type="text", text="1")], None)

    _served(body, output_map=".n")


@pytest.mark.parametrize("way", [_PRESET, f"{_PRESET}_exta"])
def test_an_output_map_leaves_a_failed_call_and_a_run_end_as_they_are(way: str) -> None:
    async def body() -> None:
        failed = await _edge(way, "failed")
        assert (failed.is_error, failed.content) == (True, FAILED.content)
        assert (await _edge(way, "run_end")).structured_content == {"k": "v"}

    _served(body, output_map="{mapped: .}")


@pytest.mark.parametrize("way", [_PRESET, f"{_PRESET}_exta"])
def test_a_schema_checked_answer_holds_what_its_generators_yield_at_every_door(way: str) -> None:
    value = {"a": ["aGk=", 2], "b": [[1, 2]]}

    async def body() -> None:
        assert await _run_tool(way, "generators_inside") == value
        assert await _handle(way, "generators_inside") == value
        assert (await _edge(way, "generators_inside")).structured_content == value

    _served(body, output_schema={"type": "object"})


@pytest.mark.parametrize("way", [_PRESET, f"{_PRESET}_exta"])
def test_a_schema_checked_media_is_its_block_and_beside_it_the_object_the_schema_describes(way: str) -> None:
    async def body() -> None:
        assert await _run_tool(way, "image") == _BLOCK_JSON
        assert await _handle(way, "image") == [BLOCK]
        wired = await _edge(way, "image")
        assert (wired.is_error, wired.content, wired.structured_content) == (False, [BLOCK], _BLOCK_JSON)

    _served(body, output_schema={"type": "object"})


def test_a_media_its_presets_schema_refuses_is_the_stages_refusal_at_every_door() -> None:
    async def body() -> None:
        with pytest.raises(ToolError) as raised:
            await _run_tool(_PRESET, "image")
        with pytest.raises(ClientToolError) as handed:
            await _handle(_PRESET, "image")
        wired = await _edge(_PRESET, "image")
        assert "'url' is a required property" in str(raised.value)
        assert str(raised.value) == str(handed.value) == wired.content[0].text

    _served(body, output_schema={"type": "object", "required": ["url"]})
    assert RUNS == ["image"] * 3


@pytest.mark.parametrize("way", _WAYS)
def test_a_media_that_is_a_run_ends_result_is_its_content_block_to_a_model_and_a_client(way: str) -> None:
    async def body() -> None:
        assert await _run_tool(way, "run_end_of_an_image") == RunEnd(run_delivery_id="rd-1", result=_BLOCK_JSON)
        assert await _handle(way, "run_end_of_an_image") == [BLOCK]
        assert (await _edge(way, "run_end_of_an_image")).content == [BLOCK]

    _served(body)
