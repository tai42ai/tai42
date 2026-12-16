"""The adapter: a handle calling the caller-given ``call(name, arguments)``, the one name check and ``on_error``."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from fastmcp.utilities.types import Audio, File, Image
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import ClientToolError

from tai42_kit.llm.platform_tools import (
    DuplicateToolNameError,
    UncarriedMediaResultError,
    check_unique_tool_names,
    media_content_block,
    on_error,
    platform_tool_handle,
    preset_arguments_schema,
    preset_tool_handle,
)


class _RecordingCall:
    """A caller-given call answering every call with ``result``, keeping each ``(name, arguments)``."""

    def __init__(self, result: Any = "ok") -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return self.result


def _tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_call", "id": "call-1", "name": name, "args": args}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_a_handle_calls_the_callers_call_with_its_name_and_the_models_arguments() -> None:
    call = _RecordingCall(result="the result")
    handle = platform_tool_handle("lookup", "Look a thing up.", call)

    message = await handle.ainvoke(_tool_call("lookup", {"q": "x", "n": 2}))

    assert call.calls == [("lookup", {"q": "x", "n": 2})]
    assert isinstance(message, ToolMessage)
    assert message.content == "the result"
    assert (handle.name, handle.description, handle.args_schema) == ("lookup", "Look a thing up.", {"type": "object"})


async def test_a_result_that_is_no_text_reaches_the_model_as_its_json_text() -> None:
    handle = platform_tool_handle("lookup", "", _RecordingCall(result={"a": [1, "é"]}))

    message = await handle.ainvoke(_tool_call("lookup", {}))

    assert message.content == '{"a": [1, "é"]}'


async def test_a_refused_call_raises_a_tool_exception_with_the_seams_text() -> None:
    async def refuse(name: str, arguments: dict[str, Any]) -> Any:
        raise ClientToolError(name, "tool lookup refused: q is required")

    handle = platform_tool_handle("lookup", "", refuse)

    with pytest.raises(ToolException, match=r"^tool lookup refused: q is required$"):
        await handle.ainvoke(_tool_call("lookup", {}))


async def test_any_other_failure_of_the_call_leaves_the_handle_as_it_is() -> None:
    async def fail(name: str, arguments: dict[str, Any]) -> Any:
        raise RuntimeError("the platform failed")

    handle = platform_tool_handle("lookup", "", fail)

    with pytest.raises(RuntimeError, match=r"^the platform failed$"):
        await handle.ainvoke(_tool_call("lookup", {}))


@pytest.mark.parametrize(
    ("media", "block"),
    [
        (
            Image(data=b"png-bytes", format="png"),
            {"type": "image", "base64": _b64(b"png-bytes"), "mime_type": "image/png"},
        ),
        (File(data=b"%PDF", format="pdf"), {"type": "file", "base64": _b64(b"%PDF"), "mime_type": "application/pdf"}),
        (
            File(data=b"plain words", format="txt"),
            {"type": "file", "base64": _b64(b"plain words"), "mime_type": "text/plain"},
        ),
    ],
    ids=["image", "file", "text-file"],
)
def test_a_media_block_is_the_librarys_content_block_of_its_kind(media: Any, block: dict[str, Any]) -> None:
    converted = dict(media_content_block(media))
    converted.pop("id")

    assert converted == block


@pytest.mark.parametrize(
    "media", [Image(data=b"png-bytes", format="png"), File(data=b"%PDF", format="pdf")], ids=["image", "file"]
)
async def test_a_media_result_reaches_the_tool_message_as_its_content_block(media: Any) -> None:
    handle = platform_tool_handle("render", "", _RecordingCall(result=media))

    message = await handle.ainvoke(_tool_call("render", {}))

    (block,) = message.content
    assert isinstance(block, dict)
    assert {key: block[key] for key in ("type", "base64", "mime_type")} == {
        key: value for key, value in media_content_block(media).items() if key in ("type", "base64", "mime_type")
    }


async def test_an_audio_result_raises_that_the_loop_carries_no_audio_block() -> None:
    handle = platform_tool_handle("listen", "", _RecordingCall(result=Audio(data=b"wav-bytes", format="wav")))

    with pytest.raises(UncarriedMediaResultError) as raised:
        await handle.ainvoke(_tool_call("listen", {}))

    assert str(raised.value) == "tool listen answered audio: the model loop carries no audio block in a tool message"
    assert (raised.value.tool, raised.value.kind) == ("listen", "audio")
    assert not isinstance(raised.value, ToolException)


async def test_a_preset_runs_its_base_tool_with_the_fixed_kwargs_under_the_models_arguments() -> None:
    preset = PresetSpec(
        name="eu_lookup", description="Look up in the EU.", base_tool="lookup", fixed_kwargs={"region": "eu"}
    )
    call = _RecordingCall(result="found")
    handle = preset_tool_handle(preset, call)

    message = await handle.ainvoke(_tool_call("eu_lookup", {"q": "x", "region": "us"}))

    assert call.calls == [("lookup", {"region": "eu", "q": "x"})]
    assert message.content == "found"
    assert (handle.name, handle.description, handle.args_schema) == (
        "eu_lookup",
        "Look up in the EU.",
        {"type": "object"},
    )


async def test_a_refused_preset_call_raises_a_tool_exception_with_the_seams_text() -> None:
    async def refuse(name: str, arguments: dict[str, Any]) -> Any:
        raise ClientToolError(name, "unknown tool lookup")

    handle = preset_tool_handle(PresetSpec(name="eu_lookup", base_tool="lookup"), refuse)

    with pytest.raises(ToolException, match=r"^unknown tool lookup$"):
        await handle.ainvoke(_tool_call("eu_lookup", {}))


def test_a_presets_arguments_are_its_base_tools_less_the_fixed_kwargs() -> None:
    preset = PresetSpec(name="eu_lookup", base_tool="lookup", fixed_kwargs={"region": "eu"})
    base = {
        "type": "object",
        "properties": {"q": {"type": "string"}, "region": {"type": "string"}, "n": {"type": "integer"}},
        "required": ["q", "region"],
    }

    assert preset_arguments_schema(preset, base) == {
        "type": "object",
        "properties": {"q": {"type": "string"}, "n": {"type": "integer"}},
        "required": ["q"],
    }


def test_a_base_schema_with_no_required_requires_nothing() -> None:
    preset = PresetSpec(name="eu_lookup", base_tool="lookup")

    assert preset_arguments_schema(preset, {"properties": {"q": {}}}) == {
        "type": "object",
        "properties": {"q": {}},
        "required": [],
    }


def test_a_malformed_base_required_raises() -> None:
    preset = PresetSpec(name="eu_lookup", base_tool="lookup")

    with pytest.raises(TypeError) as raised:
        preset_arguments_schema(preset, {"properties": {"q": {}}, "required": "q"})

    assert str(raised.value) == (
        "preset base tool 'lookup' declares a malformed input schema 'required': "
        "expected a list of property names, got 'q'"
    )


def test_distinct_names_pass_the_check() -> None:
    check_unique_tool_names(["lookup", "eu_lookup", "tool_search", "Answer"])


def test_a_name_bound_twice_is_refused_by_the_first_repeat() -> None:
    with pytest.raises(DuplicateToolNameError) as raised:
        check_unique_tool_names(["lookup", "Answer", "tool_search", "Answer", "lookup"])

    assert str(raised.value) == "duplicate tool name Answer"
    assert raised.value.name == "Answer"


def _request() -> ToolCallRequest:
    return ToolCallRequest(tool_call=_tool_call("lookup", {}), tool=None, state={}, runtime=None)  # type: ignore[arg-type]


def test_on_error_answers_a_tool_exception_with_its_text() -> None:
    assert on_error(ToolException("tool lookup refused"), _request()) == "tool lookup refused"


def test_on_error_lets_any_other_exception_propagate() -> None:
    assert on_error(RuntimeError("a platform fault"), _request()) is None
