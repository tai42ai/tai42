"""``tai session`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from .remote_harness import data_response, run_cli

_ID = "0b9e4c7e-0000-4000-8000-000000000001"


def _record(**over: object) -> dict[str, object]:
    return {"id": _ID, "agent": "assistant", "state": "opening", "compute": "none", **over}


def test_open_posts_the_agent_and_prints_the_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/sessions")
        seen["body"] = json.loads(request.content)
        return data_response(_record())

    result = run_cli(monkeypatch, handler, ["session", "open", "assistant", "--version", "2", "--keep-running"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == _ID
    assert seen["body"] == {"agent": "assistant", "agent_version": 2, "keep_running": True}


def test_open_without_options_sends_the_agent_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return data_response(_record())

    result = run_cli(monkeypatch, handler, ["session", "open", "assistant"])
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"agent": "assistant"}


def test_list_passes_the_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/sessions")
        assert dict(request.url.params) == {"state": "idle", "agent": "assistant"}
        return data_response({"items": [_record(state="idle")], "total": 1})

    result = run_cli(monkeypatch, handler, ["session", "list", "--state", "idle", "--agent", "assistant"])
    assert result.exit_code == 0, result.output
    assert "assistant" in result.output


@pytest.mark.parametrize(
    ("argv", "method", "path", "body"),
    [
        (["get", _ID], "GET", f"/api/sessions/{_ID}", None),
        (["input", _ID, "hello"], "POST", f"/api/sessions/{_ID}/input", {"text": "hello"}),
        (["stop", _ID], "POST", f"/api/sessions/{_ID}/stop", None),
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


def test_attach_prints_each_event_from_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = [
        {"seq": 1, "session_id": _ID, "turn": 0, "at": "t", "event": "session.opened", "data": {}},
        {"seq": 2, "session_id": _ID, "turn": 1, "at": "t", "event": "turn.started", "data": {"input_id": "i"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", f"/api/sessions/{_ID}/events")
        assert "last-event-id" not in request.headers
        body = "".join(
            f"id: {frame['seq']}\nevent: {frame['event']}\ndata: {json.dumps(frame)}\n\n" for frame in frames
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 0, result.output
    printed = [json.loads(line) for line in result.output.splitlines() if line.strip()]
    assert [frame["event"] for frame in printed] == ["session.opened", "turn.started"]


class _DroppedStream(httpx.SyncByteStream):
    """A body whose connection drops after its first bytes."""

    def __init__(self, first: bytes) -> None:
        self._first = first

    def __iter__(self) -> Iterator[bytes]:
        yield self._first
        raise httpx.ReadError("the connection dropped")


def _frame(seq: int, event: str) -> str:
    """One server-sent frame of the session's log: event ``event`` at ``seq``."""
    body = {"seq": seq, "session_id": _ID, "turn": 0, "at": "t", "event": event, "data": {}}
    return f"id: {seq}\nevent: {event}\ndata: {json.dumps(body)}\n\n"


def test_attach_reconnects_after_a_drop_from_the_last_printed_event(monkeypatch: pytest.MonkeyPatch) -> None:
    resumed_from: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        resumed_from.append(request.headers.get("last-event-id"))
        headers = {"content-type": "text/event-stream"}
        if len(resumed_from) == 1:
            return httpx.Response(200, stream=_DroppedStream(_frame(1, "session.opened").encode()), headers=headers)
        return httpx.Response(200, text=_frame(2, "session.closed"), headers=headers)

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 0, result.output
    assert resumed_from == [None, "1"]
    printed = [json.loads(line) for line in result.output.splitlines() if line.strip()]
    assert [frame["event"] for frame in printed] == ["session.opened", "session.closed"]


def test_attach_ends_on_a_refused_resume_point_with_the_server_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": f"session {_ID} is closed"})

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 1
    assert f"session {_ID} is closed" in result.output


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


def test_attach_reconnects_after_each_drop_from_the_last_event_printed_in_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resumed_from: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        resumed_from.append(request.headers.get("last-event-id"))
        headers = {"content-type": "text/event-stream"}
        if len(resumed_from) == 1:
            return httpx.Response(200, stream=_DroppedStream(_frame(1, "session.opened").encode()), headers=headers)
        if len(resumed_from) == 2:
            return httpx.Response(200, stream=_DroppedStream(b": keepalive\n\n"), headers=headers)
        return httpx.Response(200, text=_frame(2, "session.closed"), headers=headers)

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 0, result.output
    assert resumed_from == [None, "1", "1"]


def test_attach_ends_with_the_error_text_when_a_reconnect_cannot_be_made(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers.get("last-event-id"))
        if len(requests) == 1:
            body = {"seq": 1, "session_id": _ID, "turn": 0, "at": "t", "event": "session.opened", "data": {}}
            first = f"id: 1\nevent: session.opened\ndata: {json.dumps(body)}\n\n".encode()
            return httpx.Response(200, stream=_DroppedStream(first), headers={"content-type": "text/event-stream"})
        if len(requests) > 2:
            raise AssertionError("the attach reconnected after a connection it could not make")
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 1
    assert requests == [None, "1"]
    assert result.stderr == "Error: connection refused\n"


def test_attach_ends_with_the_error_text_when_the_first_connection_cannot_be_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers.get("last-event-id"))
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    result = run_cli(monkeypatch, handler, ["session", "attach", _ID])
    assert result.exit_code == 1
    assert requests == [None]
    assert result.stderr == "Error: connection refused\n"


def test_attach_prints_a_refused_typed_line_s_text_and_sends_the_next_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    both_sent = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append(json.loads(request.content)["text"])
            if len(sent) == 2:
                both_sent.set()
            if len(sent) == 1:
                return httpx.Response(409, json={"error": f"session {_ID} is closing"})
            return data_response({"input_id": "i2", "turn": None})
        both_sent.wait(timeout=5)
        body = {"seq": 1, "session_id": _ID, "turn": 0, "at": "t", "event": "session.closed", "data": {}}
        text = f"id: 1\nevent: session.closed\ndata: {json.dumps(body)}\n\n"
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    result = run_cli(monkeypatch, handler, ["session", "attach", _ID], stdin="first\nsecond\n")
    assert result.exit_code == 0, result.output
    assert sent == ["first", "second"]
    assert f"session {_ID} is closing" in result.output
