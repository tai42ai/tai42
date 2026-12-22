"""``tai session attach`` against a fake ``/api/*`` server: the place it keeps, its reconnects, its input and its stop.

A frame is asked of the fake stream only once the attach has printed the one before it, so what a stream does
between two frames happens after the first is printed.
"""

from __future__ import annotations

import json
import signal
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from click.testing import Result

from tai42_cli.commands import session_attach
from tai42_cli.commands._session_cursor import SessionCursor

from .remote_harness import data_response, error_response, run_cli

_ID = "0b9e4c7e-0000-4000-8000-000000000001"
_ROUTE = f"/api/sessions/{_ID}"

#: The data of each event the streams below send.
_DATA: dict[str, dict[str, object]] = {
    "turn.started": {"input_id": "i1"},
    "turn.ended": {"duration_ms": 5, "stopped": True},
    "session.closed": {"by": "alice", "forced": False},
    "message.delta": {"text": "partial"},
    "message.final": {"text": "whole"},
}


def _frame(seq: int | None, event: str, turn: int = 0) -> bytes:
    """One frame of the stream; a delta has no ``seq`` and no id."""
    body = {"seq": seq, "session_id": _ID, "turn": turn, "at": "t", "event": event, "data": _DATA.get(event, {})}
    cursor = "" if seq is None else f"id: {seq}\n"
    return f"{cursor}event: {event}\ndata: {json.dumps(body)}\n\n".encode()


class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks


def _sse(chunks: Iterator[bytes]) -> httpx.Response:
    return httpx.Response(200, stream=_Stream(chunks), headers={"content-type": "text/event-stream"})


def _dropped(*frames: bytes) -> httpx.Response:
    def chunks() -> Iterator[bytes]:
        yield from frames
        raise httpx.ReadError("the connection dropped")

    return _sse(chunks())


class _Server:
    """The fake server: one scripted answer per connection to the stream, the rest by route."""

    def __init__(self, *connections: Callable[[], httpx.Response] | httpx.Response | Exception) -> None:
        self.connections = list(connections)
        self.resumed_from: list[str | None] = []
        self.stop: Callable[[], httpx.Response] = lambda: data_response({"turn": 1})
        self.stops = 0
        self.record: Callable[[], httpx.Response] | httpx.Response | Exception = data_response(
            {"id": _ID, "state": "idle"}
        )
        self.take_input: Callable[[str], httpx.Response] = lambda _: data_response({"input_id": "i1", "turn": None})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{_ROUTE}/events":
            self.resumed_from.append(request.headers.get("last-event-id"))
            answer = self.connections.pop(0)
        elif request.url.path == f"{_ROUTE}/stop":
            self.stops += 1
            answer = self.stop()
        elif request.url.path == f"{_ROUTE}/input":
            answer = self.take_input(json.loads(request.content)["text"])
        else:
            assert (request.method, request.url.path) == ("GET", _ROUTE)
            answer = self.record
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("TAI_CLI_RECONNECT_INTERVAL_SECONDS", "0.01")
    return tmp_path


@pytest.fixture
def cursor(config_home: Path) -> SessionCursor:
    return SessionCursor("http://testserver", _ID)


def _attach(monkeypatch: pytest.MonkeyPatch, server: _Server, *options: str, json_output: bool = False) -> Result:
    return run_cli(monkeypatch, server, ["session", "attach", _ID, *options], json_output=json_output)


def _press() -> None:
    """One Ctrl-C, as the terminal sends it to the process."""
    ident = threading.main_thread().ident
    assert ident is not None
    signal.pthread_kill(ident, signal.SIGINT)


def _wait(event: threading.Event) -> None:
    assert event.wait(timeout=10)


_CLOSED = _frame(9, "session.closed")


# --- the frames and the place kept ------------------------------------------


def test_each_event_prints_as_a_line_and_the_whole_log_replays_without_a_stored_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(_sse(iter([_frame(1, "session.opened"), _frame(2, "turn.started", 1), _CLOSED])))

    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "t #0 session.opened",
        "t #1 turn.started input=i1",
        "t #0 session.closed by=alice forced=false",
    ]
    assert server.resumed_from == [None]


def test_json_prints_the_shared_line_per_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(_sse(iter([_frame(1, "turn.started", 1), _frame(None, "message.delta", 1), _CLOSED])))

    result = _attach(monkeypatch, server, json_output=True)

    assert result.exit_code == 0, result.output
    printed = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(line.get("id"), line["event"]) for line in printed] == [
        ("1", "turn.started"),
        (None, "message.delta"),
        ("9", "session.closed"),
    ]
    assert printed[1]["data"]["data"] == {"text": "partial"}


def test_the_id_is_kept_after_each_frame_that_has_one_and_read_by_the_next_run(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor
) -> None:
    kept: list[str | None] = []

    def chunks() -> Iterator[bytes]:
        for frame in (_frame(1, "session.opened"), _frame(2, "turn.started", 1), _frame(None, "message.delta", 1)):
            yield frame
            kept.append(cursor.read())

    refused = error_response("the session is gone", 404)
    first = _Server(_sse(chunks()), refused)
    assert _attach(monkeypatch, first).exit_code == 1
    assert kept == ["1", "2", "2"]

    second = _Server(_sse(iter([_CLOSED])))
    result = _attach(monkeypatch, second)

    assert second.resumed_from == ["2"]
    assert result.stdout == "t #0 session.closed by=alice forced=false\n"


def test_from_start_discards_the_stored_id(monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor) -> None:
    cursor.write("7")
    server = _Server(httpx.ConnectError("connection refused"))

    _attach(monkeypatch, server, "--from-start")

    assert server.resumed_from == [None]
    assert cursor.read() is None


def test_a_closed_session_s_history_ends_the_attach_and_removes_the_stored_id(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor
) -> None:
    result = _attach(monkeypatch, _Server(_sse(iter([_CLOSED]))))

    assert result.exit_code == 0, result.output
    assert not cursor.path.exists()


def test_a_stream_that_ends_with_nothing_left_of_a_closed_session_ends_the_attach(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor
) -> None:
    cursor.write("9")
    server = _Server(_sse(iter([])))
    server.record = data_response({"id": _ID, "state": "closed"})

    result = _attach(monkeypatch, server)

    assert (result.exit_code, result.output) == (0, "")
    assert server.resumed_from == ["9"]
    assert not cursor.path.exists()


def test_a_stream_that_ends_for_a_session_that_is_gone_prints_the_server_s_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(_sse(iter([])))
    server.record = error_response(f"no session {_ID}", 404)

    result = _attach(monkeypatch, server)

    assert result.exit_code == 1
    assert f"no session {_ID}" in result.stderr


@pytest.mark.parametrize(
    "record",
    [
        data_response({"id": _ID, "state": "idle"}),
        error_response("bad gateway", 502),
        error_response("away", 503),
        httpx.ConnectError("refused"),
    ],
)
def test_a_stream_that_ends_for_any_other_session_reconnects(
    monkeypatch: pytest.MonkeyPatch, record: httpx.Response | Exception
) -> None:
    server = _Server(_sse(iter([_frame(1, "session.opened")])), _sse(iter([_CLOSED])))
    server.record = record

    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert server.resumed_from == [None, "1"]


@pytest.mark.parametrize("status", [401, 403, 500])
def test_a_refused_read_of_the_session_whose_stream_ended_prints_the_server_s_text(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor, status: int
) -> None:
    server = _Server(_sse(iter([_frame(1, "session.opened")])), _sse(iter([_CLOSED])))
    server.record = error_response("the key may not read this session", status)

    result = _attach(monkeypatch, server)

    assert result.exit_code == 1
    assert "the key may not read this session" in result.stderr
    assert server.resumed_from == [None]
    assert cursor.read() == "1"


@pytest.mark.parametrize(
    ("status", "text"),
    [(409, "Last-Event-ID 7 is not in this session's log"), (400, "Last-Event-ID is not a sequence number")],
)
def test_a_refused_stored_id_prints_the_server_s_text_and_stays(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor, status: int, text: str
) -> None:
    cursor.write("7")

    result = _attach(monkeypatch, _Server(error_response(text, status)))

    assert result.exit_code == 1
    assert text in result.stderr
    assert cursor.read() == "7"


@pytest.mark.parametrize("options", [[], ["--from-start"]])
def test_a_place_that_cannot_be_kept_is_the_command_s_error(
    monkeypatch: pytest.MonkeyPatch, config_home: Path, cursor: SessionCursor, options: list[str]
) -> None:
    (config_home / "tai").write_text("a file where the directory belongs")

    result = _attach(monkeypatch, _Server(), *options)

    assert result.exit_code == 1
    assert result.stderr.startswith(f"Error: cannot keep the attach's place in '{cursor.path}': ")


def test_a_place_that_cannot_be_written_or_removed_is_the_command_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_: object) -> None:
        raise PermissionError("denied")

    for act in ("write", "discard"):
        with monkeypatch.context() as patch:
            patch.setattr(SessionCursor, act, refuse)
            result = _attach(monkeypatch, _Server(_sse(iter([_CLOSED]))))
        assert result.exit_code == 1
        assert result.stderr.endswith(": denied\n")


# --- the connection ---------------------------------------------------------


def test_a_drop_reconnects_from_the_last_printed_id(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(
        _dropped(_frame(1, "session.opened")),
        _dropped(b": keepalive\n\n"),
        _dropped(_frame(2, "turn.started", 1), _frame(None, "message.delta", 1)),
        _sse(iter([_CLOSED])),
    )

    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert server.resumed_from == [None, "1", "1", "2"]


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("refused"), error_response("bad gateway", 502), error_response("away", 503)]
)
def test_a_server_away_on_a_reconnect_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, failure: httpx.Response | Exception
) -> None:
    server = _Server(_dropped(_frame(1, "session.opened")), failure, _sse(iter([_CLOSED])))

    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert server.resumed_from == [None, "1", "1"]


def test_any_other_refusal_of_a_reconnect_ends_the_attach(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(_dropped(_frame(1, "session.opened")), error_response("the key was revoked", 401))

    result = _attach(monkeypatch, server)

    assert result.exit_code == 1
    assert "the key was revoked" in result.stderr


@pytest.mark.parametrize(
    ("failure", "text"),
    [(httpx.ConnectError("connection refused"), "Error: connection refused\n"), (error_response("away", 503), "away")],
)
def test_a_first_connection_that_cannot_be_made_ends_the_attach(
    monkeypatch: pytest.MonkeyPatch, failure: httpx.Response | Exception, text: str
) -> None:
    server = _Server(failure)

    result = _attach(monkeypatch, server)

    assert result.exit_code == 1
    assert text in result.stderr
    assert server.resumed_from == [None]


def test_the_attempts_used_up_end_the_attach(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(_dropped(_frame(None, "message.delta", 1)), *[httpx.ConnectError("refused")] * 3)

    result = _attach(monkeypatch, server, "--reconnect-interval", "0.05", "--reconnect-attempts", "3")

    assert result.exit_code == 1
    assert result.stdout == "t #1 message.delta partial\n"
    assert result.stderr == "connection lost after 3 attempts\n"
    assert len(server.resumed_from) == 4


def test_the_defaults_are_ten_attempts_a_second_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_CLI_RECONNECT_INTERVAL_SECONDS")
    waits: list[float] = []
    clock = SimpleNamespace(sleep=waits.append, monotonic=lambda: 0.0)
    monkeypatch.setattr(session_attach, "time", clock)
    server = _Server(_dropped(), *[httpx.ConnectError("refused")] * 10)

    result = _attach(monkeypatch, server)

    assert result.stderr == "connection lost after 10 attempts\n"
    assert waits == [0, *[1.0] * 10]


@pytest.mark.parametrize(("open_seconds", "connections"), [(2.0, 5), (1.9, 3)])
def test_a_connection_open_for_the_interval_resets_the_count(
    monkeypatch: pytest.MonkeyPatch, open_seconds: float, connections: int
) -> None:
    now = [0.0]
    monkeypatch.setattr(session_attach, "time", SimpleNamespace(sleep=lambda _: None, monotonic=lambda: now[0]))

    def idle() -> Iterator[bytes]:
        yield b": keepalive\n\n"
        now[0] += open_seconds
        raise httpx.ReadError("the connection dropped")

    refused = httpx.ConnectError("refused")
    server = _Server(_dropped(), refused, lambda: _sse(idle()), refused, refused)

    result = _attach(monkeypatch, server, "--reconnect-interval", "2", "--reconnect-attempts", "2")

    assert result.stderr == "connection lost after 2 attempts\n"
    assert len(server.resumed_from) == connections


def test_the_read_of_the_session_is_no_part_of_the_connection_s_time(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(session_attach, "time", SimpleNamespace(sleep=lambda _: None, monotonic=lambda: now[0]))
    server = _Server(*[lambda: _sse(iter([]))] * 3, _sse(iter([_CLOSED])))

    def slow_read() -> httpx.Response:
        now[0] += 5
        return error_response("away", 503)

    server.record = slow_read

    result = _attach(monkeypatch, server, "--reconnect-interval", "2", "--reconnect-attempts", "2")

    assert result.stderr == "connection lost after 2 attempts\n"
    assert len(server.resumed_from) == 3


# --- the typed lines --------------------------------------------------------


class _Terminal:
    """A terminal's stdin that gives ``lines``."""

    def __init__(self, *lines: str) -> None:
        self._lines = lines

    def isatty(self) -> bool:
        return True

    def __iter__(self) -> Iterator[str]:
        return iter(self._lines)


def test_each_typed_line_is_sent_and_a_refused_one_prints_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_attach, "sys", SimpleNamespace(stdin=_Terminal("first\n", "\n", "second\n", "third\n")))
    sent: list[str] = []
    all_sent = threading.Event()

    def chunks() -> Iterator[bytes]:
        yield _frame(None, "message.delta", 1)
        _wait(all_sent)
        yield _CLOSED

    def take(text: str) -> httpx.Response:
        sent.append(text)
        if text == "first":
            return error_response("the session is closing", 409)
        if text == "second":
            raise httpx.ReadError("no answer")
        all_sent.set()
        return data_response({"input_id": "i3", "turn": 2})

    server = _Server(_sse(chunks()))
    server.take_input = take
    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert sent == ["first", "second", "third"]
    assert result.stderr == "the session is closing\nno answer\n"
    assert "i3" not in result.output


def test_piped_stdin_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(_sse(iter([_CLOSED])))
    server.take_input = lambda text: pytest.fail(f"{text!r} was sent")

    result = run_cli(monkeypatch, server, ["session", "attach", _ID], stdin="typed\n")

    assert result.exit_code == 0, result.output


def test_a_failure_of_the_terminal_s_reader_ends_the_attach(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken(_Terminal):
        def __iter__(self) -> Iterator[str]:
            raise OSError("the terminal is gone")

    monkeypatch.setattr(session_attach, "sys", SimpleNamespace(stdin=_Broken()))
    left = threading.Event()

    def chunks() -> Iterator[bytes]:
        left.wait(timeout=10)
        yield b""

    result = _attach(monkeypatch, _Server(_sse(chunks())))
    left.set()

    assert isinstance(result.exception, OSError)


# --- Ctrl-C -----------------------------------------------------------------


def _pressed_stream(
    monkeypatch: pytest.MonkeyPatch, server: _Server, *after_the_answer: bytes, before: tuple[bytes, ...] = ()
) -> Iterator[bytes]:
    """A stream in whose running turn 2 Ctrl-C is pressed, the stop answered, ``after_the_answer`` printed, then
    Ctrl-C pressed again: the second press writes a stop where the first has ended, and detaches where it is open."""
    answered = threading.Event()
    asked = threading.Event()
    second_asked = threading.Event()
    may_answer = threading.Event()

    def stop() -> httpx.Response:
        if server.stops == 2:
            second_asked.set()
            return error_response("no turn is running or waiting", 409)
        asked.set()
        _wait(may_answer)
        return data_response({"turn": 2})

    server.stop = stop
    stop_answered = session_attach._Attach._stop_answered

    def told(self: session_attach._Attach, *args: object) -> None:
        stop_answered(self, *args)  # type: ignore[arg-type]
        answered.set()

    monkeypatch.setattr(session_attach._Attach, "_stop_answered", told)

    def chunks() -> Iterator[bytes]:
        yield _frame(3, "turn.started", 2)
        _press()
        _wait(asked)
        yield from before
        may_answer.set()
        _wait(answered)
        yield from after_the_answer
        _press()
        second_asked.wait(timeout=10)

    return chunks()


@pytest.mark.parametrize(
    "end",
    [
        _frame(4, "turn.ended", 2),
        _frame(4, "turn.started", 3),
        _frame(4, "session.expired"),
        _frame(4, "session.closed"),
    ],
)
@pytest.mark.parametrize("before_the_answer", [True, False])
def test_a_stop_ends_at_an_event_that_can_only_follow_it(
    monkeypatch: pytest.MonkeyPatch, end: bytes, before_the_answer: bool
) -> None:
    server = _Server()
    before, after = ((end,), ()) if before_the_answer else ((), (end,))
    server.connections.append(_sse(_pressed_stream(monkeypatch, server, *after, before=before)))

    result = _attach(monkeypatch, server)

    assert result.exit_code == 0, result.output
    assert server.stops == 2
    assert result.stderr == "no turn is running or waiting\n"


@pytest.mark.parametrize(
    "other",
    [
        _frame(4, "turn.ended", 1),
        _frame(4, "session.failed"),
        _frame(None, "message.delta", 2),
        _frame(4, "turn.started", 2),
    ],
)
def test_a_press_after_the_stop_is_answered_detaches_at_once(monkeypatch: pytest.MonkeyPatch, other: bytes) -> None:
    server = _Server()
    server.connections.append(_sse(_pressed_stream(monkeypatch, server, other)))

    result = _attach(monkeypatch, server)

    assert (result.exit_code, result.stderr) == (0, "")
    assert server.stops == 1


_WAITING = "waiting for the stop to be confirmed; press Ctrl-C again to leave now\n"
_LEFT = "left before the stop was confirmed; the turn may still be running\n"


def _waiting_stream(
    monkeypatch: pytest.MonkeyPatch, *, presses: int, then: Callable[[], Iterator[bytes]]
) -> Iterator[bytes]:
    """A stream in whose running turn 1 Ctrl-C is pressed ``presses`` times at once, each taken in before ``then``."""
    pressed = threading.Semaphore(0)
    interrupted = session_attach._Attach._interrupted

    def counted(self: session_attach._Attach) -> None:
        try:
            interrupted(self)
        finally:
            pressed.release()

    monkeypatch.setattr(session_attach._Attach, "_interrupted", counted)

    def chunks() -> Iterator[bytes]:
        yield _frame(1, "turn.started", 1)
        yield _frame(None, "message.delta", 1)
        for _ in range(presses):
            _press()
            assert pressed.acquire(timeout=10)
        yield from then()

    return chunks()


def test_a_press_before_the_stop_is_answered_waits_for_the_answer_and_detaches(
    monkeypatch: pytest.MonkeyPatch, cursor: SessionCursor
) -> None:
    left, may_answer = threading.Event(), threading.Event()

    def stop() -> httpx.Response:
        _wait(may_answer)
        return data_response({"turn": 1})

    def then() -> Iterator[bytes]:
        yield _frame(2, "message.final", 1)
        may_answer.set()
        left.wait(timeout=10)

    server = _Server(_sse(_waiting_stream(monkeypatch, presses=2, then=then)))
    server.stop = stop
    result = _attach(monkeypatch, server)
    left.set()

    assert (result.exit_code, result.stderr) == (0, _WAITING)
    assert "#1 message.final" in result.stdout
    assert "turn.ended" not in result.stdout
    assert server.stops == 1
    assert cursor.read() == "2"


def test_a_further_press_leaves_before_the_stop_is_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = threading.Event()

    def stop() -> httpx.Response:
        left.wait(timeout=10)
        return data_response({"turn": 1})

    def then() -> Iterator[bytes]:
        left.wait(timeout=10)
        yield b""

    server = _Server(_sse(_waiting_stream(monkeypatch, presses=3, then=then)))
    server.stop = stop
    result = _attach(monkeypatch, server)
    left.set()

    assert (result.exit_code, result.stderr) == (1, _WAITING + _LEFT)


@pytest.mark.parametrize(
    ("answer", "exit_code", "text"),
    [
        (error_response("no turn is running or waiting", 409), 0, "no turn is running or waiting"),
        (error_response("not yours", 404), 1, "not yours"),
        (httpx.ReadError("no answer came"), 1, "no answer came"),
    ],
)
def test_the_stop_s_refusal_or_silence_ends_a_waiting_detach(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response | Exception, exit_code: int, text: str
) -> None:
    left, may_answer = threading.Event(), threading.Event()

    def stop() -> httpx.Response:
        _wait(may_answer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def then() -> Iterator[bytes]:
        may_answer.set()
        left.wait(timeout=10)
        yield b""

    server = _Server(_sse(_waiting_stream(monkeypatch, presses=2, then=then)))
    server.stop = stop
    result = _attach(monkeypatch, server)
    left.set()

    assert result.exit_code == exit_code
    assert result.stderr.startswith(_WAITING)
    assert text in result.stderr


@pytest.mark.parametrize("over_before_the_second_press", [True, False])
@pytest.mark.parametrize(("end", "kept"), [("session.expired", "2"), ("session.closed", None)])
def test_a_session_that_ends_before_the_stop_is_answered_lets_the_detach_go(
    monkeypatch: pytest.MonkeyPatch,
    cursor: SessionCursor,
    end: str,
    kept: str | None,
    over_before_the_second_press: bool,
) -> None:
    left = threading.Event()

    def stop() -> httpx.Response:
        left.wait(timeout=10)
        return data_response({"turn": 1})

    def then() -> Iterator[bytes]:
        yield _frame(2, end)
        if over_before_the_second_press:
            _press()
        left.wait(timeout=10)

    presses = 1 if over_before_the_second_press else 2
    server = _Server(_sse(_waiting_stream(monkeypatch, presses=presses, then=then)))
    server.stop = stop
    result = _attach(monkeypatch, server)
    left.set()

    assert (result.exit_code, result.stderr) == (0, "" if over_before_the_second_press else _WAITING)
    assert cursor.read() == kept


def _pressed_once(left: threading.Event) -> Iterator[bytes]:
    yield _frame(1, "session.opened")
    _press()
    left.wait(timeout=10)


def test_a_press_with_nothing_to_stop_prints_the_answer_and_detaches(monkeypatch: pytest.MonkeyPatch) -> None:
    left = threading.Event()
    server = _Server(_sse(_pressed_once(left)))
    server.stop = lambda: error_response("no turn is running or waiting", 409)

    result = _attach(monkeypatch, server)
    left.set()

    assert result.exit_code == 0, result.output
    assert result.stderr == "no turn is running or waiting\n"


@pytest.mark.parametrize("failure", [error_response("not yours", 404), httpx.ReadError("no answer came")])
def test_any_other_outcome_of_the_stop_ends_the_attach(
    monkeypatch: pytest.MonkeyPatch, failure: httpx.Response | Exception
) -> None:
    left = threading.Event()

    def stop() -> httpx.Response:
        if isinstance(failure, Exception):
            raise failure
        return failure

    server = _Server(_sse(_pressed_once(left)))
    server.stop = stop
    result = _attach(monkeypatch, server)
    left.set()

    assert result.exit_code == 1
    assert ("not yours" if isinstance(failure, httpx.Response) else "no answer came") in result.stderr


def test_the_interrupt_handler_is_given_back(monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGINT)

    _attach(monkeypatch, _Server(_sse(iter([_CLOSED]))))

    assert signal.getsignal(signal.SIGINT) is before
    assert signal.set_wakeup_fd(-1) == -1
