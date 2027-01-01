"""The adapter: a handle calling the caller-given ``call(name, arguments)``, the one name check and ``on_error``."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp.utilities.types import Audio, File, Image
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolCall, ToolMessage
from langchain_core.tools import ToolException
from langgraph.prebuilt import ToolRuntime
from mcp.types import Annotations, BlobResourceContents, EmbeddedResource, ResourceLink, TextContent
from pydantic import AnyUrl
from pydantic_core import to_jsonable_python
from tai42_contract.interactions import SUSPENDED_INTERACTION_MARKER_KEY, SuspendedInteraction
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import ClientToolError

from tai42_kit.interactions.park_marker import suspended_interaction_marker
from tai42_kit.llm.platform_tools import (
    DuplicateToolNameError,
    UncarriedMediaResultError,
    check_unique_tool_names,
    current_tool_call_id,
    message_pause,
    on_error,
    platform_tool_handle,
    preset_arguments_schema,
    preset_tool_handle,
)

_OPEN = {"type": "object"}


class _RecordingCall:
    """A caller-given call answering every call with ``result``, keeping each ``(name, arguments)``."""

    def __init__(self, result: Any = "ok") -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return self.result


def _tool_call(name: str, args: dict[str, Any]) -> ToolCall:
    return ToolCall(type="tool_call", id="call-1", name=name, args=args)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_a_handle_calls_the_callers_call_with_its_name_and_the_models_arguments() -> None:
    call = _RecordingCall(result="the result")
    schema = {"type": "object", "properties": {"q": {"type": "string"}, "n": {"type": "integer"}}, "required": ["n"]}
    handle = platform_tool_handle("lookup", "Look a thing up.", call, schema)

    message = await handle.ainvoke(_tool_call("lookup", {"q": "x", "n": 2}))

    assert call.calls == [("lookup", {"q": "x", "n": 2})]
    assert isinstance(message, ToolMessage)
    assert message.content == "the result"
    assert (handle.name, handle.description, handle.args_schema) == ("lookup", "Look a thing up.", schema)


@pytest.mark.parametrize("by_preset", [False, True])
@pytest.mark.parametrize("argument", ["config", "run_manager", "callbacks", "self", "args", "kwargs"])
async def test_an_argument_of_any_name_reaches_the_call(by_preset: bool, argument: str) -> None:
    call = _RecordingCall()
    preset = PresetSpec(name="lookup", base_tool="lookup")
    handle = preset_tool_handle(preset, call, _OPEN) if by_preset else platform_tool_handle("lookup", "", call, _OPEN)

    await handle.ainvoke(_tool_call("lookup", {argument: {"a": 1}, "q": "x"}))

    assert call.calls == [("lookup", {argument: {"a": 1}, "q": "x"})]


@pytest.mark.parametrize("by_preset", [False, True])
async def test_a_running_handle_reads_the_id_of_the_models_call_and_nothing_outside_it(by_preset: bool) -> None:
    read: list[str | None] = []

    async def call(name: str, arguments: dict[str, Any]) -> str:
        read.append(current_tool_call_id())
        return "ok"

    preset = PresetSpec(name="lookup", base_tool="base")
    handle = preset_tool_handle(preset, call, _OPEN) if by_preset else platform_tool_handle("lookup", "", call, _OPEN)

    await handle.ainvoke(_tool_call("lookup", {}))
    await handle.ainvoke({"q": "x"})

    assert read == ["call-1", None]
    assert current_tool_call_id() is None


async def test_a_result_that_is_no_text_reaches_the_model_as_its_json_text() -> None:
    handle = platform_tool_handle("lookup", "", _RecordingCall(result={"a": [1, "é"]}), _OPEN)

    message = await handle.ainvoke(_tool_call("lookup", {}))

    assert message.content == '{"a": [1, "é"]}'


@pytest.mark.parametrize(
    ("value", "content"),
    [
        (
            ["a caption", {"type": "image", "data": "eA==", "mimeType": "image/png"}],
            '["a caption", {"type": "image", "data": "eA==", "mimeType": "image/png"}]',
        ),
        (
            [{"type": "image", "data": "eA=="}] * 2,
            '[{"type": "image", "data": "eA=="}, {"type": "image", "data": "eA=="}]',
        ),
        ([{"type": "file", "id": 7}], '[{"type": "file", "id": 7}]'),
        ([{"type": "text", "text": "é"}], '[{"type": "text", "text": "é"}]'),
        ([{"type": "event"}], '[{"type": "event"}]'),
        (["one", "two"], ["one", "two"]),
        ([], []),
    ],
    ids=["text-and-image", "two-images", "file", "text", "other-type", "strings", "empty"],
)
async def test_a_list_holding_more_than_texts_reaches_the_model_as_its_json_text(value: Any, content: Any) -> None:
    handle = platform_tool_handle("lookup", "", _RecordingCall(result=value), _OPEN)

    message = await handle.ainvoke(_tool_call("lookup", {}))

    assert message.content == content


async def test_a_refused_call_raises_a_tool_exception_with_the_seams_text() -> None:
    async def refuse(name: str, arguments: dict[str, Any]) -> Any:
        raise ClientToolError(name, "tool lookup refused: q is required")

    handle = platform_tool_handle("lookup", "", refuse, _OPEN)

    with pytest.raises(ToolException, match=r"^tool lookup refused: q is required$"):
        await handle.ainvoke(_tool_call("lookup", {}))


async def test_any_other_failure_of_the_call_leaves_the_handle_as_it_is() -> None:
    async def fail(name: str, arguments: dict[str, Any]) -> Any:
        raise RuntimeError("the platform failed")

    handle = platform_tool_handle("lookup", "", fail, _OPEN)

    with pytest.raises(RuntimeError, match=r"^the platform failed$"):
        await handle.ainvoke(_tool_call("lookup", {}))


def _without_ids(content: Any) -> list[dict[str, Any]]:
    assert isinstance(content, list)
    return [{key: value for key, value in block.items() if key != "id"} for block in content]


_LINK = ResourceLink(type="resource_link", uri=AnyUrl("file:///a.txt"), name="a")
_LINK_JSON = (
    '{"name": "a", "title": null, "uri": "file:///a.txt", "description": null, "mimeType": null, '
    '"size": null, "icons": null, "annotations": null, "_meta": null, "type": "resource_link"}'
)


def _blob(mime: str | None, data: bytes, uri: str = "file:///a.bin") -> EmbeddedResource:
    return EmbeddedResource(
        type="resource", resource=BlobResourceContents(uri=AnyUrl(uri), mimeType=mime, blob=_b64(data))
    )


def _resource_json(uri: str, mime: str | None) -> str:
    return (
        f'{{"type": "resource", "resource": {{"uri": "{uri}", "mimeType": {json.dumps(mime)}, "_meta": null}}, '
        '"annotations": null, "_meta": null}'
    )


async def test_media_content_is_carried_block_by_block_in_its_order() -> None:
    content = [
        TextContent(type="text", text="the chart"),
        Image(data=b"png-bytes", format="png").to_image_content(),
        _blob("application/pdf", b"%PDF", "file:///a.pdf"),
        _blob("image/png", b"png-blob", "file:///b.png"),
        _blob(None, b"raw", "file:///c"),
        TextContent(type="text", text="the end"),
    ]
    handle = platform_tool_handle("render", "", _RecordingCall(result=content), _OPEN)

    message = await handle.ainvoke(_tool_call("render", {}))

    assert _without_ids(message.content) == [
        {"type": "text", "text": "the chart"},
        {"type": "image", "base64": _b64(b"png-bytes"), "mime_type": "image/png"},
        {"type": "text", "text": _resource_json("file:///a.pdf", "application/pdf")},
        {"type": "file", "base64": _b64(b"%PDF"), "mime_type": "application/pdf"},
        {"type": "text", "text": _resource_json("file:///b.png", "image/png")},
        {"type": "image", "base64": _b64(b"png-blob"), "mime_type": "image/png"},
        {"type": "text", "text": _resource_json("file:///c", None)},
        {"type": "file", "base64": _b64(b"raw"), "mime_type": "application/octet-stream"},
        {"type": "text", "text": "the end"},
    ]


async def test_an_annotated_image_is_led_by_its_json_without_its_data() -> None:
    annotated = Image(data=b"png-bytes", format="png").to_image_content()
    annotated.annotations = Annotations(priority=0.5)
    handle = platform_tool_handle("render", "", _RecordingCall(result=[annotated]), _OPEN)

    message = await handle.ainvoke(_tool_call("render", {}))

    assert _without_ids(message.content) == [
        {
            "type": "text",
            "text": '{"type": "image", "mimeType": "image/png", "annotations": {"audience": null, "priority": 0.5}, '
            '"_meta": null}',
        },
        {"type": "image", "base64": _b64(b"png-bytes"), "mime_type": "image/png"},
    ]


async def test_plaintext_and_links_are_carried_as_text_blocks_of_their_json() -> None:
    content = [
        _LINK,
        File(data=b"plain words", format="txt").to_resource_content(),
        _blob("text/plain", b"plain blob", "file:///p.txt"),
        _blob("text/csv", b"a,b", "file:///t.csv"),
        Image(data=b"png-bytes", format="png").to_image_content(),
    ]
    handle = platform_tool_handle("read", "", _RecordingCall(result=content), _OPEN)

    message = await handle.ainvoke(_tool_call("read", {}))

    assert _without_ids(message.content) == [
        {"type": "text", "text": _LINK_JSON},
        {
            "type": "text",
            "text": '{"type": "resource", "resource": {"uri": "file:///resource.plain", "mimeType": "text/plain", '
            '"_meta": null, "text": "plain words"}, "annotations": null, "_meta": null}',
        },
        {
            "type": "text",
            "text": '{"type": "resource", "resource": {"uri": "file:///p.txt", "mimeType": "text/plain", '
            f'"_meta": null, "blob": "{_b64(b"plain blob")}"}}, "annotations": null, "_meta": null}}',
        },
        {
            "type": "text",
            "text": '{"type": "resource", "resource": {"uri": "file:///t.csv", "mimeType": "text/csv", '
            f'"_meta": null, "blob": "{_b64(b"a,b")}"}}, "annotations": null, "_meta": null}}',
        },
        {"type": "image", "base64": _b64(b"png-bytes"), "mime_type": "image/png"},
    ]


async def test_a_resource_link_reads_as_the_json_text_of_the_same_link_in_a_result_holding_no_media() -> None:
    linked = platform_tool_handle(
        "link", "", _RecordingCall(result=[_LINK, File(data=b"x", format="pdf").to_resource_content()]), _OPEN
    )
    plain = platform_tool_handle("link", "", _RecordingCall(result=to_jsonable_python(_LINK)), _OPEN)

    with_media = await linked.ainvoke(_tool_call("link", {}))
    without_media = await plain.ainvoke(_tool_call("link", {}))

    assert with_media.content[0]["text"] == without_media.content == _LINK_JSON


_AUDIO = Audio(data=b"wav-bytes", format="wav").to_audio_content()
_AUDIO_BLOB = _blob("audio/wav", b"wav-bytes", "file:///a.wav")
_BESIDE = [TextContent(type="text", text="a recording"), Image(data=b"png-bytes", format="png").to_image_content()]


@pytest.mark.parametrize(
    "content",
    [[_AUDIO], [*_BESIDE, _AUDIO], [_AUDIO_BLOB], [*_BESIDE, _AUDIO_BLOB]],
    ids=["audio alone", "audio among others", "audio blob alone", "audio blob among others"],
)
async def test_content_holding_an_audio_raises_the_refusal_that_ends_the_call(content: Any) -> None:
    handle = platform_tool_handle("listen", "", _RecordingCall(result=content), _OPEN)

    with pytest.raises(UncarriedMediaResultError) as raised:
        await handle.ainvoke(_tool_call("listen", {}))

    assert str(raised.value) == "tool listen answered audio, which the model call does not pass to the model"
    assert (raised.value.tool, raised.value.kind) == ("listen", "audio")
    assert not isinstance(raised.value, ToolException)


async def test_a_presets_audio_refusal_names_its_base_tool() -> None:
    preset = PresetSpec(name="clip", base_tool="listen", description="", fixed_kwargs={})
    handle = preset_tool_handle(preset, _RecordingCall(result=[_AUDIO]), _OPEN)

    with pytest.raises(UncarriedMediaResultError, match=r"^tool listen answered audio, "):
        await handle.ainvoke(_tool_call("clip", {}))


async def test_mcp_content_holding_no_media_passes_as_any_other_result() -> None:
    content = [TextContent(type="text", text="hi")]
    handle = platform_tool_handle("say", "", _RecordingCall(result=content), _OPEN)

    message = await handle.ainvoke(_tool_call("say", {}))

    assert message.content == str(content)


async def test_a_preset_runs_its_base_tool_with_the_fixed_kwargs_under_the_models_arguments() -> None:
    preset = PresetSpec(
        name="eu_lookup", description="Look up in the EU.", base_tool="lookup", fixed_kwargs={"region": "eu"}
    )
    call = _RecordingCall(result="found")
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    handle = preset_tool_handle(preset, call, schema)

    message = await handle.ainvoke(_tool_call("eu_lookup", {"q": "x", "region": "us"}))

    assert call.calls == [("lookup", {"region": "eu", "q": "x"})]
    assert message.content == "found"
    assert (handle.name, handle.description, handle.args_schema) == (
        "eu_lookup",
        "Look up in the EU.",
        schema,
    )


async def test_a_refused_preset_call_raises_a_tool_exception_with_the_seams_text() -> None:
    async def refuse(name: str, arguments: dict[str, Any]) -> Any:
        raise ClientToolError(name, "unknown tool lookup")

    handle = preset_tool_handle(PresetSpec(name="eu_lookup", base_tool="lookup"), refuse, _OPEN)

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


@pytest.mark.parametrize("key", ["$defs", "definitions"])
def test_a_presets_arguments_keep_the_definitions_its_base_tools_point_to(key: str) -> None:
    preset = PresetSpec(name="p", base_tool="base", fixed_kwargs={"fixed": 1})
    place = {"type": "object", "properties": {"city": {"type": "string"}}}
    base = {
        "type": "object",
        key: {"Place": place},
        "properties": {"fixed": {"type": "integer"}, "where": {"$ref": f"#/{key}/Place"}},
        "required": ["fixed", "where"],
    }

    assert preset_arguments_schema(preset, base) == {
        "type": "object",
        key: {"Place": place},
        "properties": {"where": {"$ref": f"#/{key}/Place"}},
        "required": ["where"],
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
    runtime: ToolRuntime[None, dict[str, Any]] = ToolRuntime(
        state={}, context=None, config={}, stream_writer=lambda _chunk: None, tool_call_id="call-1", store=None
    )
    return ToolCallRequest(tool_call=_tool_call("lookup", {}), tool=None, state={}, runtime=runtime)


def test_on_error_answers_a_tool_exception_with_its_text() -> None:
    assert on_error(ToolException("tool lookup refused"), _request()) == "tool lookup refused"


def test_on_error_lets_any_other_exception_propagate() -> None:
    assert on_error(RuntimeError("a platform fault"), _request()) is None


_PAUSE = SuspendedInteraction(
    interaction_id="q1", expiry_at=datetime(2030, 1, 2, tzinfo=UTC), resume_owner="go_on", caller_interaction_ids=["q1"]
)
_PAUSE_MARKER = suspended_interaction_marker(
    "q1", _PAUSE.expiry_at, "go_on", interaction_ids=["q1"], caller_interaction_ids=["q1"]
)


@pytest.mark.parametrize("by_preset", [False, True])
@pytest.mark.parametrize(
    ("result", "paused"), [(_PAUSE, True), (_PAUSE_MARKER, False), (json.dumps(_PAUSE_MARKER), False)]
)
async def test_only_a_call_that_returned_a_pause_is_read_as_one(result: Any, paused: bool, by_preset: bool) -> None:
    call = _RecordingCall(result=result)
    preset = PresetSpec(name="lookup", base_tool="base")
    handle = preset_tool_handle(preset, call, _OPEN) if by_preset else platform_tool_handle("lookup", "", call, _OPEN)

    message = await handle.ainvoke(_tool_call("lookup", {}))

    assert json.loads(message.content) == _PAUSE_MARKER
    assert message_pause(message) == (_PAUSE_MARKER[SUSPENDED_INTERACTION_MARKER_KEY] if paused else None)
