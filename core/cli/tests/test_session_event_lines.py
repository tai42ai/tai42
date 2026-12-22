"""The attach's human form: each event's line, and which deltas a message's final is compared with."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_cli.commands._session_event_lines import SessionEventLines, session_line_start

_AT = "2026-01-02T03:04:05+00:00"


def _frame(event: str, data: dict[str, Any], *, turn: int = 1, work_id: str | None = None) -> dict[str, Any]:
    frame: dict[str, Any] = {"seq": 1, "session_id": "s1", "turn": turn, "at": _AT, "event": event, "data": data}
    return frame if work_id is None else {**frame, "work_id": work_id}


def _delta(text: str, *, turn: int = 1, work_id: str | None = None) -> dict[str, Any]:
    return _frame("message.delta", {"text": text}, turn=turn, work_id=work_id)


def _reasoning(text: str) -> dict[str, Any]:
    return _frame("reasoning.delta", {"text": text})


def _final(text: str, *, turn: int = 1, work_id: str | None = None, structured: Any = None) -> dict[str, Any]:
    return _frame("message.final", {"text": text, "structured": structured}, turn=turn, work_id=work_id)


def _ended(*, turn: int = 1) -> dict[str, Any]:
    return _frame("turn.ended", {"stopped": False, "duration_ms": 5}, turn=turn)


def _printed(*frames: dict[str, Any], columns: int = 80) -> str:
    """Everything the frames print, each line's timestamp left out."""
    lines = SessionEventLines(line_start=session_line_start)
    return "".join(lines.print_of(frame, columns=columns) for frame in frames).replace(f"{_AT} #", "#")


def test_a_line_opens_with_the_time_as_sent_the_turn_and_the_event() -> None:
    frame = _frame("error", {"code": "sleep_failed", "message": "no room"}, turn=0)
    assert (
        SessionEventLines(line_start=session_line_start).print_of(frame, columns=80)
        == f"{_AT} #0 error sleep_failed: no room\n"
    )


_ORIGIN = {"source": "engine", "kind": None}


@pytest.mark.parametrize(
    ("event", "data", "line"),
    [
        (
            "session.opened",
            {"id": "s1", "version": 2, "origin": {"key": "é"}, "closed_at": None},
            'id=s1 version=2 origin={"key": "é"} closed_at=',
        ),
        ("session.asleep", {}, ""),
        ("session.expired", {"expires_at": _AT, "cause": "lifetime"}, f"expires_at={_AT} cause=lifetime"),
        ("session.closed", {"by": "alice", "forced": True}, "by=alice forced=true"),
        ("session.failed", {"code": "shutdown_failed", "message": "stuck"}, "code=shutdown_failed message=stuck"),
        ("kind.shutdown_failed", {"cause": "stuck"}, "cause=stuck"),
        ("input.received", {"input_id": "i1", "text": "hello", "attachments": [], "door": "api"}, "[api] hello"),
        (
            "input.queued",
            {"input_id": "i1", "text": None, "attachments": ["a", "b"], "door": "api"},
            "[api] +2 attachments",
        ),
        (
            "input.dropped",
            {"input_id": "i1", "text": "hello", "attachments": ["a"], "door": "api", "cause": "key revoked"},
            "[api] hello +1 attachments dropped: key revoked",
        ),
        ("turn.started", {"input_id": "i1"}, "input=i1"),
        ("turn.started", {"origin": _ORIGIN}, 'origin={"source": "engine", "kind": null}'),
        ("turn.ended", {"stopped": False, "duration_ms": 12}, "duration=12ms"),
        (
            "turn.ended",
            {
                "stopped": True,
                "duration_ms": 12,
                "cause": "engine gone",
                "origin": {"source": "engine", "kind": "tick"},
            },
            'duration=12ms stopped cause=engine gone origin={"source": "engine", "kind": "tick"}',
        ),
        ("tool.call", {"call_id": "c1", "name": "read", "arguments": {"path": "a"}}, 'read {"path": "a"}'),
        ("bridge.call", {"call_id": "c1", "name": "status", "arguments": {}}, "status {}"),
        ("bridge.call", {"call_id": "c1", "name": "status"}, "status (arguments not stored)"),
        (
            "tool.result",
            {"call_id": "c1", "name": "read", "ok": True, "result": "one\ntwo", "error": None},
            'read ok\n"one\\ntwo"',
        ),
        (
            "tool.result",
            {"call_id": "c1", "name": "read", "ok": False, "result": None, "error": "no such file"},
            "read error: no such file",
        ),
        ("bridge.result", {"call_id": "c1", "name": "status", "ok": True, "result": [1, 2]}, "status ok\n[1, 2]"),
        ("bridge.result", {"call_id": "c1", "name": "status", "ok": True, "result": None}, "status ok\nnull"),
        ("bridge.result", {"call_id": "c1", "name": "status", "ok": True}, "status ok\n(result not stored)"),
        (
            "bridge.result",
            {"call_id": "c1", "name": "status", "ok": False, "error": "stopped"},
            "status error: stopped",
        ),
        ("ask.answered", {"ask_id": "q1", "by": "alice"}, "q1 by=alice"),
        ("ask.expired", {"ask_id": "q1", "on_expiry": "fail"}, "q1"),
        ("ask.withdrawn", {"ask_id": "q1", "cause": "worker lost"}, "q1 cause=worker lost"),
        ("background.started", {"work_id": "w1", "label": "index files"}, "w1 index files"),
        (
            "background.finished",
            {"work_id": "w1", "ok": True, "result": "done", "result_path": None},
            'w1 ok=true\n"done"',
        ),
        (
            "background.finished",
            {"work_id": "w1", "ok": False, "result": "cut", "result_path": "out/w1"},
            'w1 ok=false result_path=out/w1\n"cut"',
        ),
        ("background.lost", {"work_id": "w1", "cause": "engine gone"}, "w1 lost: engine gone"),
        ("usage", {"input_tokens": 0, "output_tokens": 7, "cost_usd": 0.25}, "in=0 out=7 cost=0.25"),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}, "in= out= cost="),
        ("tools.changed", {"added": ["a", "b"], "removed": ["c"]}, "+a +b -c"),
        ("error", {"code": "event_refused", "message": "no"}, "event_refused: no"),
        ("later.event", {"a": [1], "b": None}, '{"a": [1], "b": null}'),
    ],
)
def test_each_event_prints_its_summary(event: str, data: dict[str, Any], line: str) -> None:
    assert _printed(_frame(event, data)) == f"#1 {event} {line}".rstrip(" ") + "\n"


@pytest.mark.parametrize(
    ("data", "under"),
    [
        (
            {"answer_format": "free", "schema": {"type": "object"}},
            'schema={"type": "object"}\nanswer with: tai interactions answer q1 --text <reply>',
        ),
        (
            {"answer_format": "select", "options": ["a", "b"]},
            'options=["a", "b"]\nanswer with: tai interactions answer q1 --answer <json>',
        ),
        (
            {"answer_format": "confirm", "payload": {"amount": 3}},
            'payload={"amount": 3}\nanswer with: tai interactions answer q1 --answer <json>',
        ),
        (
            {"answer_format": "external", "url": "https://tai.example/connect"},
            "url=https://tai.example/connect\ncontinue at the link above",
        ),
    ],
)
def test_an_ask_prints_what_it_carries_and_where_it_is_answered(data: dict[str, Any], under: str) -> None:
    ask = _frame("ask", {"ask_id": "q1", "question": "Which\none?", "expiry_at": _AT, **data})
    assert _printed(ask) == f"#1 ask q1 {data['answer_format']}: Which\none?\n{under}\n"


def test_a_result_is_cut_to_the_terminals_width() -> None:
    exact = _frame("tool.result", {"call_id": "c1", "name": "read", "ok": True, "result": "x" * 8, "error": None})
    assert _printed(exact, columns=10).splitlines()[1] == f'"{"x" * 8}"'
    assert _printed(exact, columns=9).splitlines()[1] == f'"{"x" * 7}…'


def test_control_characters_are_stripped_and_a_texts_line_breaks_and_tabs_kept() -> None:
    dirty = "one\r\n\ttwo\x1b[2J\x9b\u200b"
    clean = "one\n\ttwo[2J"
    assert _printed(_final(dirty)) == f"#1 message.final {clean}\n"
    assert _printed(_delta(dirty)) == f"#1 message.delta {clean}"
    received = _frame("input.received", {"input_id": "i1", "text": dirty, "attachments": [], "door": "a\x1bpi"})
    assert _printed(received) == f"#1 input.received [api] {clean}\n"
    assert _printed(_frame("tool.call", {"call_id": "c1", "name": "re\x07ad", "arguments": {"a": "\x9b"}})) == (
        '#1 tool.call read {"a": ""}\n'
    )
    result = {"call_id": "c1", "name": "read", "ok": True, "result": "\x9bx", "error": None}
    assert _printed(_frame("tool.result", result)) == '#1 tool.result read ok\n"x"\n'
    assert _printed(_frame("later\x1b.event", {})) == "#1 later.event {}\n"
    assert _printed(_frame("session.failed", {"cau\x07se\x9b": "v\x07"})) == "#1 session.failed cause=v\n"


def test_deltas_grow_one_line_and_an_equal_final_is_not_printed_again() -> None:
    assert _printed(_delta("Hel"), _delta("lo"), _final("Hello")) == "#1 message.delta Hello\n#1 message.final\n"


def test_a_final_is_compared_with_the_text_as_sent() -> None:
    assert _printed(_delta("a\x1bb"), _final("a\x1bb")) == "#1 message.delta ab\n#1 message.final\n"
    assert _printed(_delta("ab"), _final("a\x1bb")) == "#1 message.delta ab\n#1 message.final ab\n"


def test_a_final_whose_deltas_were_not_all_printed_is_printed_whole() -> None:
    assert _printed(_delta("lo"), _final("Hello")) == "#1 message.delta lo\n#1 message.final Hello\n"


@pytest.mark.parametrize(
    ("frames", "text"),
    [((), "#1 message.final Done"), ((_delta("Done"),), "#1 message.delta Done\n#1 message.final")],
)
def test_a_structured_value_is_a_line_of_its_own(frames: tuple[dict[str, Any], ...], text: str) -> None:
    assert _printed(*frames, _final("Done", structured={"a": 1})) == f'{text}\nstructured={{"a": 1}}\n'


def test_a_turns_second_final_is_compared_with_its_own_deltas() -> None:
    assert _printed(_delta("one"), _final("one"), _delta("two"), _final("two"), _final("two")) == (
        "#1 message.delta one\n#1 message.final\n#1 message.delta two\n#1 message.final\n#1 message.final two\n"
    )


@pytest.mark.parametrize("later_turn", [1, 2], ids=["the running turn's work", "an earlier turn's work"])
def test_a_works_message_is_its_own_beside_a_turns(later_turn: int) -> None:
    printed = _printed(
        _delta("tu", turn=later_turn),
        _delta("wo", work_id="w1"),
        _delta("rn", turn=later_turn),
        _delta("rk", work_id="w1"),
        _final("work", work_id="w1"),
        _final("turn", turn=later_turn),
    )
    assert printed == (
        f"#{later_turn} message.delta tu\n#1 message.delta wo\n#{later_turn} message.delta rn\n"
        f"#1 message.delta rk\n#1 message.final\n#{later_turn} message.final\n"
    )


def test_two_works_of_one_turn_stream_apart() -> None:
    assert _printed(_delta("a", work_id="w1"), _delta("b", work_id="w2"), _final("a", work_id="w1")) == (
        "#1 message.delta a\n#1 message.delta b\n#1 message.final\n"
    )


def test_a_reasoning_delta_has_its_own_line_and_enters_no_comparison() -> None:
    printed = _printed(_delta("Hel"), _reasoning("hm"), _reasoning("m"), _delta("lo"), _final("Hello"))
    assert printed == ("#1 message.delta Hel\n#1 reasoning.delta hmm\n#1 message.delta lo\n#1 message.final\n")


def test_another_event_ends_the_open_line_and_not_the_message() -> None:
    call = _frame("tool.call", {"call_id": "c1", "name": "read", "arguments": {}})
    assert _printed(_delta("Hel"), call, _delta("lo"), _final("Hello")) == (
        "#1 message.delta Hel\n#1 tool.call read {}\n#1 message.delta lo\n#1 message.final\n"
    )


def test_a_retried_turns_final_is_printed_once_after_a_failed_turns_partial_text() -> None:
    failed = _frame("session.failed", {"code": "engine", "message": "gone"}, turn=0)
    printed = _printed(_delta("Hel"), failed, _delta("Hello", turn=2), _final("Hello", turn=2))
    assert printed == (
        "#1 message.delta Hel\n#0 session.failed code=engine message=gone\n#2 message.delta Hello\n#2 message.final\n"
    )


_WORK_FINISHED = _frame("background.finished", {"work_id": "w1", "ok": True, "result": "", "result_path": None})
_WORK_LOST = _frame("background.lost", {"work_id": "w1", "cause": "failed"}, work_id="w1")


@pytest.mark.parametrize(
    ("end", "work_id"),
    [
        (_ended(), None),
        (_WORK_FINISHED, "w1"),
        (_WORK_LOST, "w1"),
        (_frame("session.failed", {"code": "c", "message": "m"}, turn=0), None),
        (_frame("session.closed", {"by": "alice", "forced": False}, turn=0), "w1"),
        (_frame("session.expired", {"expires_at": _AT, "cause": "lifetime"}, turn=0), "w1"),
    ],
)
def test_an_end_of_what_emits_a_message_ends_the_message(end: dict[str, Any], work_id: str | None) -> None:
    printed = _printed(_delta("part", work_id=work_id), end, _final("part", work_id=work_id))
    assert printed.endswith("#1 message.final part\n")


def test_a_turns_end_leaves_its_works_message_open_and_a_works_end_its_turns() -> None:
    assert _printed(_delta("part", work_id="w1"), _ended(), _final("part", work_id="w1")).endswith("message.final\n")
    assert _printed(_delta("part"), _WORK_LOST, _final("part")).endswith("message.final\n")


def test_the_open_line_is_ended_once() -> None:
    lines = SessionEventLines(line_start=session_line_start)
    assert lines.end_open_line() == ""
    lines.print_of(_delta("Hel"), columns=80)
    assert lines.end_open_line() == "\n"
    assert lines.end_open_line() == ""
    assert lines.print_of(_delta("lo"), columns=80) == f"{_AT} #1 message.delta lo"
    assert lines.print_of(_final("Hello"), columns=80) == f"\n{_AT} #1 message.final\n"
