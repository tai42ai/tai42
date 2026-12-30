"""``tai model call`` exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import Result
from pydantic import TypeAdapter
from tai42_contract.tools import ToolRetry
from typer.main import get_command

from tai42_cli.commands import model

from .remote_harness import data_response, error_response, run_cli

_RESULT = {"run_id": "r1", "answer": "a cat", "usage": {"input_tokens": 3, "output_tokens": 2, "cost_usd": None}}
_PAUSE = {"kind": "asks", "asks": [{"ask_id": "a1"}], "suspended": True}


def _events(*frames: tuple[str, Any]) -> httpx.Response:
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in frames)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def _answering(
    *frames: tuple[str, Any], seen: dict[str, Any] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/model-call"
        if seen is not None:
            seen["accept"] = request.headers["accept"]
            seen["body"] = json.loads(request.content)
        return _events(*frames)

    return handler


def test_the_flags_are_the_fields_of_their_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text('{"title": "Answer", "type": "object"}')
    presets = tmp_path / "presets.json"
    presets.write_text('[{"name": "lookup", "base_tool": "search", "fixed_kwargs": {}}]')
    seen: dict[str, Any] = {}
    argv = [
        "model",
        "call",
        "hello",
        "--instructions",
        "Be brief.",
        "--tool",
        "search",
        "--tool",
        "fetch_*",
        "--presets",
        f"@{presets}",
        "--stop-after-tool",
        "search",
        "--stop-after-tool",
        "lookup",
        "--retry",
        "not_known",
        "--response-format",
        f"@{schema}",
        "--structured-output-retries",
        "0",
        "--llm-provider",
        "openai",
        "--llm-kwargs",
        '{"model": "m"}',
        "--max-steps",
        "4",
        "--context-overflow",
        '{"methods": ["trimming"], "trimming": {"max_tokens": 900}}',
        "--thread",
        "notes",
        "--checkpoint",
        "c1",
        "--checkpoint-provider",
        "memory",
        "--thread-retention",
        '{"waiting_minutes": 30}',
        "--unseen",
        '[{"role": "user", "content": "earlier"}]',
        "--system-content",
        "{}",
        "--user-content",
        '{"cache_control": {"type": "ephemeral"}}',
    ]

    result = run_cli(monkeypatch, _answering(("result", _RESULT), seen=seen), argv)

    assert result.exit_code == 0, result.output
    assert seen["accept"] == "text/event-stream"
    assert seen["body"] == {
        "input": {"text": "hello", "unseen": [{"role": "user", "content": "earlier"}]},
        "instructions": {"content": "Be brief."},
        "tools": ["search", "fetch_*"],
        "presets": [{"name": "lookup", "base_tool": "search", "fixed_kwargs": {}}],
        "stop_after_tools": ["search", "lookup"],
        "retry": "not_known",
        "response_format": {"title": "Answer", "type": "object"},
        "structured_output_retries": 0,
        "llm_provider": "openai",
        "llm_kwargs": {"model": "m"},
        "max_steps": 4,
        "context_overflow": {"methods": ["trimming"], "trimming": {"max_tokens": 900}},
        "thread": "notes",
        "checkpoint": "c1",
        "checkpoint_provider": "memory",
        "thread_retention": {"waiting_minutes": 30},
        "system_content_kwargs": {},
        "user_content_kwargs": {"cache_control": {"type": "ephemeral"}},
    }


def test_the_retry_flag_is_helped_by_the_field_s_own_words_and_takes_its_levels_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = TypeAdapter(ToolRetry).json_schema()["description"]
    [flag] = [option for option in get_command(model.app).params if option.name == "retry"]
    assert words in getattr(flag, "help", "")

    refused = run_cli(monkeypatch, _answering(("result", _RESULT)), ["model", "call", "hi", "--retry", "always"])
    assert refused.exit_code != 0
    assert "never_reached" in refused.output


def test_instructions_are_read_from_the_file_named(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Answer in French.\n")
    seen: dict[str, Any] = {}

    result = run_cli(
        monkeypatch,
        _answering(("result", _RESULT), seen=seen),
        ["model", "call", "hi", "--instructions", f"@{prompt}"],
    )

    assert result.exit_code == 0, result.output
    assert seen["body"]["instructions"] == {"content": "Answer in French.\n"}


@pytest.mark.parametrize(
    ("flag", "field", "value"),
    [
        ("--context-overflow", "context_overflow", {"summarization": {"trigger_tokens": 500}}),
        ("--thread-retention", "thread_retention", {"waiting_minutes": 30, "finished_minutes": 5}),
    ],
)
def test_the_call_s_own_settings_are_read_from_the_file_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str, field: str, value: dict[str, Any]
) -> None:
    own = tmp_path / "own.json"
    own.write_text(json.dumps(value))
    seen: dict[str, Any] = {}

    result = run_cli(monkeypatch, _answering(("result", _RESULT), seen=seen), ["model", "call", "hi", flag, f"@{own}"])

    assert result.exit_code == 0, result.output
    assert seen["body"] == {"input": {"text": "hi"}, field: value}


def test_each_attached_file_is_uploaded_and_a_url_handed_on_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    seen: dict[str, Any] = {"uploads": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/media":
            seen["uploads"].append(b"png" in request.content and b'filename="shot.png"' in request.content)
            return data_response({"media_id": "m1", "kind": "image", "mime": "image/png"})
        seen["body"] = json.loads(request.content)
        return _events(("result", _RESULT))

    url = "https://example.com/cat.png"
    result = run_cli(monkeypatch, handler, ["model", "call", "--attach", url, "--attach", str(shot)])

    assert result.exit_code == 0, result.output
    assert seen["uploads"] == [True]
    assert seen["body"] == {"input": {"attachments": [{"url": url}, "m1"]}}


def test_a_flag_takes_its_field_s_place_in_the_input_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    request_file = tmp_path / "call.json"
    request_file.write_text(
        json.dumps({"input": {"text": "old", "unseen": []}, "thread": "a", "subject": {"kind": "k", "key": "1"}})
    )
    seen: dict[str, Any] = {}

    result = run_cli(
        monkeypatch,
        _answering(("result", _RESULT), seen=seen),
        ["model", "call", "new", "--thread", "b", "--input-file", str(request_file)],
    )

    assert result.exit_code == 0, result.output
    assert seen["body"] == {
        "input": {"text": "new", "unseen": []},
        "thread": "b",
        "subject": {"kind": "k", "key": "1"},
    }


def test_the_input_file_is_read_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    result = run_cli(
        monkeypatch,
        _answering(("result", _RESULT), seen=seen),
        ["model", "call", "--input-file", "-"],
        stdin='{"input": {"text": "hi"}}',
    )

    assert result.exit_code == 0, result.output
    assert seen["body"] == {"input": {"text": "hi"}}


@pytest.mark.parametrize(
    ("result_frame", "json_output", "printed"),
    [
        (_RESULT, False, "a cat\n"),
        ({**_RESULT, "answer": {"label": "cat"}}, False, json.dumps({"label": "cat"}, indent=2) + "\n"),
        ({"run_id": "r1", "pause": _PAUSE, "usage": _RESULT["usage"]}, False, json.dumps(_PAUSE, indent=2) + "\n"),
        ({**_RESULT, "answer": None}, False, ""),
        (_RESULT, True, json.dumps(_RESULT, indent=2) + "\n"),
        ({**_RESULT, "answer": None}, True, json.dumps({**_RESULT, "answer": None}, indent=2) + "\n"),
    ],
)
def test_the_result_prints_its_answer_or_pause_and_json_the_whole_object(
    monkeypatch: pytest.MonkeyPatch, result_frame: dict[str, Any], json_output: bool, printed: str
) -> None:
    frames = (("message.delta", {"text": "a "}), ("usage", result_frame["usage"]), ("result", result_frame))

    result = run_cli(monkeypatch, _answering(*frames), ["model", "call", "hi"], json_output=json_output)

    assert result.exit_code == 0, result.output
    assert result.stdout == printed


@pytest.mark.parametrize("field", ["answer", "pause"])
def test_a_structured_answer_or_pause_is_stripped_of_control_characters(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    frame = {"run_id": "r1", field: {"label": "c\x9bat"}, "usage": _RESULT["usage"]}

    result = run_cli(monkeypatch, _answering(("result", frame)), ["model", "call", "hi"])

    assert result.exit_code == 0, result.output
    assert result.stdout == json.dumps({"label": "cat"}, indent=2) + "\n"


_USAGE_LINE = "usage in=3 out=2 cost="


def _streamed(monkeypatch: pytest.MonkeyPatch, *frames: tuple[str, Any]) -> Result:
    return run_cli(monkeypatch, _answering(*frames), ["model", "call", "hi", "--stream"])


def test_stream_prints_text_streamed_then_final_once(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _streamed(
        monkeypatch,
        ("message.delta", {"text": "a "}),
        ("message.delta", {"text": "cat"}),
        ("message.final", {"text": "a cat"}),
        ("usage", _RESULT["usage"]),
        ("result", _RESULT),
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == f"message.delta a cat\nmessage.final\n{_USAGE_LINE}\nresult run_id=r1\n"


def test_stream_prints_each_step_s_text_once_around_a_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _streamed(
        monkeypatch,
        ("message.delta", {"text": "let me look"}),
        ("tool.call", {"call_id": "c1", "name": "search", "arguments": {"q": "cat"}}),
        ("tool.result", {"call_id": "c1", "name": "search", "ok": True, "result": "found"}),
        ("message.delta", {"text": "a cat"}),
        ("message.final", {"text": "a cat"}),
        ("usage", _RESULT["usage"]),
        ("result", _RESULT),
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "message.delta let me look\n"
        'tool.call search {"q": "cat"}\n'
        'tool.result search ok\n"found"\n'
        "message.delta a cat\n"
        "message.final\n"
        f"{_USAGE_LINE}\n"
        "result run_id=r1\n"
    )


def test_stream_prints_a_structured_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    structured = {"label": "cat"}
    result = _streamed(
        monkeypatch,
        ("message.final", {"text": "", "structured": structured}),
        ("usage", _RESULT["usage"]),
        ("result", {**_RESULT, "answer": structured}),
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == f'message.final\nstructured={{"label": "cat"}}\n{_USAGE_LINE}\nresult run_id=r1\n'


def test_stream_prints_a_pause_under_its_result_line(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _streamed(
        monkeypatch,
        ("message.delta", {"text": "asking"}),
        ("result", {"run_id": "r1", "pause": _PAUSE, "usage": _RESULT["usage"]}),
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == f"message.delta asking\nresult run_id=r1\n{json.dumps(_PAUSE)}\n"


def test_stream_ends_the_open_line_before_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    message = "the model refused the request: quota"

    result = _streamed(
        monkeypatch,
        ("message.delta", {"text": "a"}),
        ("error", {"code": "provider_error", "message": message}),
    )

    assert result.exit_code == 1
    assert result.stdout == "message.delta a\n"
    assert result.stderr.count(message) == 1


def test_stream_ends_the_open_line_where_the_stream_stops_without_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _streamed(monkeypatch, ("message.delta", {"text": "a"}))

    assert result.exit_code == 1
    assert result.stdout == "message.delta a\n"


def test_stream_under_json_prints_each_frame_as_its_json_line(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = (
        ("message.delta", {"text": "a cat"}),
        ("message.final", {"text": "a cat"}),
        ("usage", _RESULT["usage"]),
        ("result", _RESULT),
    )

    result = run_cli(monkeypatch, _answering(*frames), ["model", "call", "hi", "--stream"], json_output=True)

    assert result.exit_code == 0, result.output
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"event": name, "data": data} for name, data in frames
    ]


@pytest.mark.parametrize("stream", [False, True])
def test_an_error_frame_prints_its_message_and_exits_non_zero(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    message = "the model call reached its step bound (4) without an answer"
    argv = ["model", "call", "hi", *(["--stream"] if stream else [])]

    result = run_cli(
        monkeypatch, _answering(("error", {"code": "step_bound", "message": message})), argv, json_output=stream
    )

    assert result.exit_code == 1
    assert message in result.stderr


def test_a_stream_that_ends_without_its_result_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answering(("message.delta", {"text": "a"})), ["model", "call", "hi"])

    assert result.exit_code == 1
    assert "the model call's stream ended without its result" in result.stderr


def test_a_refusal_prints_the_server_s_text(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "unseen needs a thread"

    result = run_cli(monkeypatch, lambda _: error_response(refusal, 400), ["model", "call", "hi"])

    assert result.exit_code == 1
    assert refusal in result.stderr


def test_a_refused_upload_calls_no_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return error_response("not an image", 415)

    result = run_cli(monkeypatch, handler, ["model", "call", "look", "--attach", str(shot)])

    assert result.exit_code == 1
    assert "not an image" in result.stderr
    assert paths == ["/api/media"]


def test_an_unreadable_attachment_sends_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"nothing is sent, yet {request.url.path} was")

    result = run_cli(monkeypatch, handler, ["model", "call", "look", "--attach", str(tmp_path / "missing.png")])

    assert result.exit_code == 2


def test_an_answer_holding_unicode_line_separators_arrives_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = "one\u2028two\u2029three\x85four"
    frame = json.dumps({**_RESULT, "answer": answer}, ensure_ascii=False)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"event: result\ndata: {frame}\n\n".encode())

    result = run_cli(monkeypatch, handler, ["model", "call", "hi"], json_output=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["answer"] == answer
