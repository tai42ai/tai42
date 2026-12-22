"""``tai session`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, table_cell

_ID = "0b9e4c7e-0000-4000-8000-000000000001"


def _record(**over: object) -> dict[str, object]:
    return {"id": _ID, "agent": "assistant", "state": "opening", "compute": "none", **over}


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        ([], {}),
        (["--version", "2"], {"agent_version": 2}),
        (["--keep-running"], {"keep_running": True}),
        (["--no-keep-running"], {"keep_running": False}),
    ],
)
def test_open_sends_the_given_options_alone_and_prints_the_id(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, object]
) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/sessions")
        seen["body"] = json.loads(request.content)
        return data_response(_record())

    result = run_cli(monkeypatch, handler, ["session", "open", "assistant", *options])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{_ID}\n"
    assert seen["body"] == {"agent": "assistant", **sent}


@pytest.mark.parametrize("argv", [["open", "assistant"], ["fork", _ID]])
def test_a_new_session_prints_its_record_under_json(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    record = _record(forked_from=None)

    result = run_cli(monkeypatch, lambda _: data_response(record), ["session", *argv], json_output=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == record


def test_list_passes_the_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/sessions")
        assert dict(request.url.params) == {"state": "idle", "agent": "assistant"}
        return data_response({"items": [_record(state="idle")], "total": 1})

    result = run_cli(monkeypatch, handler, ["session", "list", "--state", "idle", "--agent", "assistant"])
    assert result.exit_code == 0, result.output
    assert "assistant" in result.output


def test_list_prints_its_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _record(
        owner="alice",
        origin=None,
        forked_from={"session": "s0", "turn": 2},
        agent_version=3,
        opened_at="2026-01-01T00:00:00Z",
        last_turn_at=None,
    )

    result = run_cli(monkeypatch, lambda _: data_response({"items": [row], "total": 1}), ["session", "list"])

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].split() == [
        "id",
        "origin_key",
        "forked_from",
        "agent",
        "agent_version",
        "state",
        "compute",
        "opened_at",
        "last_turn_at",
    ]
    assert table_cell(result.stdout, "forked_from") == '{"session": "s0", "turn": 2}'
    assert table_cell(result.stdout, "agent_version") == "3"
    assert table_cell(result.stdout, "last_turn_at") == ""


@pytest.mark.parametrize(
    ("origin", "origin_key"),
    [
        ({"record": {"kind": "route", "id": "r1"}, "key": "chat-line:alice"}, "chat-line:alice"),
        ({"record": {"kind": "schedule", "id": "nightly"}, "key": "nightly"}, "nightly"),
        ({"record": {"kind": "hook", "id": "alerts"}, "key": "alerts"}, "alerts"),
        (None, ""),
    ],
)
def test_list_prints_the_key_of_the_record_that_opened_the_session(
    monkeypatch: pytest.MonkeyPatch, origin: object, origin_key: str
) -> None:
    payload = {"items": [_record(origin=origin)], "total": 1}

    table = run_cli(monkeypatch, lambda _: data_response(payload), ["session", "list"])
    raw = run_cli(monkeypatch, lambda _: data_response(payload), ["session", "list"], json_output=True)

    assert table_cell(table.stdout, "origin_key") == origin_key
    assert json.loads(raw.stdout) == payload


@pytest.mark.parametrize(
    ("argv", "answer"),
    [
        (["get", _ID], _record(compute_detail=None, usage={"input_tokens": 3})),
        (["input", _ID, "hello"], {"input_id": "i1", "turn": None}),
        (["stop", _ID], {"turn": 4}),
        (["close", _ID], _record(state="closing")),
        (["agent-version", _ID], _record(agent_version=3)),
        (["rewind", _ID, "2"], _record(state="idle")),
    ],
)
def test_each_answer_prints_as_a_field_table(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], answer: dict[str, object]
) -> None:
    result = run_cli(monkeypatch, lambda _: data_response(answer), ["session", *argv])

    assert result.exit_code == 0, result.output
    header, _, *rows = result.stdout.splitlines()
    assert header.split() == ["field", "value"]
    printed = {field: value for field, *value in (row.rstrip().split(maxsplit=1) for row in rows)}
    assert printed == {
        field: [] if value is None else [value if isinstance(value, str) else json.dumps(value)]
        for field, value in answer.items()
    }


@pytest.mark.parametrize(
    ("argv", "method", "path", "body"),
    [
        (["get", _ID], "GET", f"/api/sessions/{_ID}", None),
        (["input", _ID, "hello"], "POST", f"/api/sessions/{_ID}/input", {"text": "hello"}),
        (["stop", _ID], "POST", f"/api/sessions/{_ID}/stop", None),
        (["close", _ID], "POST", f"/api/sessions/{_ID}/close", {"force": False}),
        (["close", _ID, "--force"], "POST", f"/api/sessions/{_ID}/close", {"force": True}),
        (["agent-version", _ID, "3"], "POST", f"/api/sessions/{_ID}/agent-version", {"version": 3}),
        (["agent-version", _ID], "POST", f"/api/sessions/{_ID}/agent-version", {}),
        (["rewind", _ID, "2"], "POST", f"/api/sessions/{_ID}/rewind", {"turn": 2}),
        (["fork", _ID, "2"], "POST", f"/api/sessions/{_ID}/fork", {"turn": 2}),
        (["fork", _ID], "POST", f"/api/sessions/{_ID}/fork", {}),
    ],
)
def test_each_act_reaches_its_route(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], method: str, path: str, body: object
) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (method, path)
        seen["body"] = json.loads(request.content) if request.content else None
        return data_response(_record())

    result = run_cli(monkeypatch, handler, ["session", *argv], json_output=True)
    assert result.exit_code == 0, result.output
    assert seen["body"] == body


def test_input_attach_uploads_each_file_then_sends_its_media_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/media":
            seen["upload"] = b"png" in request.content and b'filename="shot.png"' in request.content
            return data_response({"media_id": "m1", "kind": "image", "mime": "image/png"})
        seen["body"] = json.loads(request.content)
        return data_response({"input_id": "i1", "turn": None})

    result = run_cli(monkeypatch, handler, ["session", "input", _ID, "look", "--attach", str(shot)])
    assert result.exit_code == 0, result.output
    assert seen == {"upload": True, "body": {"text": "look", "attachments": ["m1"]}}


def test_fork_prints_the_new_session_s_id(monkeypatch: pytest.MonkeyPatch) -> None:
    new_id = "0b9e4c7e-0000-4000-8000-000000000002"

    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(_record(id=new_id, forked_from={"session": _ID, "turn": None}))

    result = run_cli(monkeypatch, handler, ["session", "fork", _ID])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == new_id


def test_fork_strips_control_characters_from_the_id_it_prints(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, lambda r: data_response(_record(id="s\x07-1\x9b")), ["session", "fork", _ID])
    assert (result.exit_code, result.stdout) == (0, "s-1\n")


def test_input_reads_its_text_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return data_response({"input_id": "i1", "turn": 1})

    result = run_cli(monkeypatch, handler, ["session", "input", _ID, "-"], stdin="one\ntwo")
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"text": "one\ntwo"}


@pytest.mark.parametrize(("status", "text"), [(413, "the file is over the bound"), (415, "not an image")])
def test_a_refused_upload_sends_no_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, text: str
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return error_response(text, status)

    result = run_cli(monkeypatch, handler, ["session", "input", _ID, "look", "--attach", str(shot)])
    assert result.exit_code == 1
    assert text in result.stderr
    assert paths == ["/api/media"]


def test_an_attached_folder_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"nothing is sent, yet {request.url.path} was")

    result = run_cli(monkeypatch, handler, ["session", "input", _ID, "look", "--attach", str(tmp_path)])
    assert result.exit_code == 2


def test_a_refusal_prints_the_server_s_text(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "a turn is running: stop it or pass force"

    result = run_cli(monkeypatch, lambda _: error_response(refusal, 409), ["session", "close", _ID])

    assert result.exit_code == 1
    assert refusal in result.stderr
