"""A frame's bytes: every frame both ways, the bound and the spill, and every fault with its text."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, get_args

import pytest

from tai42_agents.claude_code.engine.codec import (
    ProtocolFault,
    frame_bytes,
    frame_id,
    read_body,
    read_down_frame,
    read_up_frame,
    split_frame_id,
    write_down_frame,
    write_up_frame,
)
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    Attachment,
    CallFrame,
    CallResultFrame,
    ConnectionSignin,
    CredentialsFrame,
    DescribeFrame,
    DescribeResultFrame,
    DownFrame,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    FrameError,
    HelloFrame,
    InterruptFrame,
    OpenTurn,
    RaisedAsk,
    ReachTool,
    RelayEndFrame,
    RewindFrame,
    RewindResultFrame,
    SettingSignin,
    ShutdownFrame,
    ShutdownResultFrame,
    StartFrame,
    TakenFrame,
    ToolPermission,
    TurnDoneFrame,
    TurnFrame,
    TurnInput,
    TurnOpenedFrame,
    UnseenLine,
    UpFrame,
)

from ._fetch_nothing import fetch_nothing
from ._waits import DEADLINE_SECONDS

BOUND = 262144

# Each down frame beside the members its JSON holds, ``v`` and ``type`` apart.
DOWN: list[tuple[DownFrame, dict[str, Any]]] = [
    (
        StartFrame(
            options={"model": "opus", "agents": {"a": {"tools": ["Read"]}}},
            frame_max_bytes=BOUND,
            scrub_transcript=True,
            log_tail_lines=20,
            lock_wait_interval_seconds=0.2,
            event_result_max_bytes=65536,
            turn_timeout_seconds=3600,
            exec_timeout_seconds=60,
            remote_control="s-1",
        ),
        {
            "options": {"model": "opus", "agents": {"a": {"tools": ["Read"]}}},
            "frame_max_bytes": BOUND,
            "scrub_transcript": True,
            "log_tail_lines": 20,
            "lock_wait_interval_seconds": 0.2,
            "event_result_max_bytes": 65536,
            "turn_timeout_seconds": 3600,
            "exec_timeout_seconds": 60,
            "remote_control": "s-1",
        },
    ),
    (
        StartFrame(
            options={"model": "opus", "agents": {"a": {"tools": ["Read"]}}},
            frame_max_bytes=BOUND,
            scrub_transcript=True,
            log_tail_lines=20,
            lock_wait_interval_seconds=0.2,
            event_result_max_bytes=65536,
            turn_timeout_seconds=3600,
            exec_timeout_seconds=60,
            remote_control=None,
        ),
        {
            "options": {"model": "opus", "agents": {"a": {"tools": ["Read"]}}},
            "frame_max_bytes": BOUND,
            "scrub_transcript": True,
            "log_tail_lines": 20,
            "lock_wait_interval_seconds": 0.2,
            "event_result_max_bytes": 65536,
            "turn_timeout_seconds": 3600,
            "exec_timeout_seconds": 60,
            "remote_control": None,
        },
    ),
    (
        AttachFrame(acknowledged=None, turn=None, asks=[], held=[]),
        {"acknowledged": None, "turn": None, "asks": [], "held": []},
    ),
    (
        AttachFrame(
            acknowledged="e/7",
            turn=OpenTurn(turn=3, frame_id="e/5"),
            asks=[RaisedAsk(frame_id="e/6", ask_id="a")],
            held=["e/4"],
        ),
        {
            "acknowledged": "e/7",
            "turn": {"turn": 3, "frame_id": "e/5"},
            "asks": [{"frame_id": "e/6", "ask_id": "a"}],
            "held": ["e/4"],
        },
    ),
    (
        AttachFrame(acknowledged="e/7", turn=OpenTurn(turn=3, frame_id=None), asks=[], held=[]),
        {"acknowledged": "e/7", "turn": {"turn": 3, "frame_id": None}, "asks": [], "held": []},
    ),
    (
        TurnFrame(
            id="d1",
            turn=3,
            input=TurnInput(
                text="hé \ud83d",
                attachments=[Attachment(path="p.png", media_type="image/png", kind="image")],
                unseen=[
                    UnseenLine(
                        role="assistant",
                        content="Sent.",
                        attachments=[Attachment(path="q.pdf", media_type="application/pdf", kind="document")],
                    )
                ],
            ),
            reach=[ReachTool(name="status", description="The status.")],
        ),
        {
            "id": "d1",
            "turn": 3,
            "input": {
                "text": "hé \ud83d",
                "attachments": [{"path": "p.png", "media_type": "image/png", "kind": "image"}],
                "unseen": [
                    {
                        "role": "assistant",
                        "content": "Sent.",
                        "attachments": [{"path": "q.pdf", "media_type": "application/pdf", "kind": "document"}],
                    }
                ],
            },
            "reach": [{"name": "status", "description": "The status."}],
        },
    ),
    (
        TurnFrame(id="d1", turn=3, input=TurnInput(text=None, attachments=[], unseen=[]), reach=[]),
        {"id": "d1", "turn": 3, "input": {"text": None, "attachments": [], "unseen": []}, "reach": []},
    ),
    (InterruptFrame(id="d2", turn=3), {"id": "d2", "turn": 3}),
    (
        AnswerFrame(id="d3", ask_id="a", outcome="answered", answer={"q1": "Red"}),
        {"id": "d3", "ask_id": "a", "outcome": "answered", "answer": {"q1": "Red"}},
    ),
    (
        AnswerFrame(id="d3", ask_id="a", outcome="answered", answer=None),
        {"id": "d3", "ask_id": "a", "outcome": "answered", "answer": None},
    ),
    (AnswerFrame(id="d3", ask_id="a", outcome="expired"), {"id": "d3", "ask_id": "a", "outcome": "expired"}),
    (
        AnswerFrame(id="d3", ask_id="a", outcome="withdrawn", cause="stopped"),
        {"id": "d3", "ask_id": "a", "outcome": "withdrawn", "cause": "stopped"},
    ),
    (CallResultFrame(call_id="c", ok=True, result=[1, None]), {"call_id": "c", "ok": True, "result": [1, None]}),
    (CallResultFrame(call_id="c", ok=True, result=None), {"call_id": "c", "ok": True, "result": None}),
    (CallResultFrame(call_id="c", ok=False, error="no"), {"call_id": "c", "ok": False, "error": "no"}),
    (
        DescribeResultFrame(name="status", definition={"schema": {"type": "object"}}),
        {"name": "status", "definition": {"schema": {"type": "object"}}},
    ),
    (DescribeResultFrame(name="status", error="no"), {"name": "status", "error": "no"}),
    (AckFrame(seq=4), {"seq": 4}),
    (AskRaisedFrame(seq=4, ask_id="a"), {"seq": 4, "ask_id": "a"}),
    (AskRaisedFrame(seq=4, error="no"), {"seq": 4, "error": "no"}),
    (
        CredentialsFrame(
            id="d4",
            signin=ConnectionSignin(way="api_key", label="API key"),
            secret=["ANTHROPIC_API_KEY", "X_TOKEN"],
            options={},
        ),
        {
            "id": "d4",
            "signin": {"way": "api_key", "label": "API key"},
            "secret": ["ANTHROPIC_API_KEY", "X_TOKEN"],
            "options": {},
        },
    ),
    (
        CredentialsFrame(id="d4", signin=SettingSignin(setting="KEY"), secret=[], options={"model": None}),
        {"id": "d4", "signin": {"setting": "KEY"}, "secret": [], "options": {"model": None}},
    ),
    (TurnOpenedFrame(seq=4, turn=5), {"seq": 4, "turn": 5}),
    (TurnOpenedFrame(seq=4, error="turn 3 ended"), {"seq": 4, "error": "turn 3 ended"}),
    (RewindFrame(id="d5", turn=2), {"id": "d5", "turn": 2}),
    (ShutdownFrame(id="d6"), {"id": "d6"}),
]

FAILURE = {"code": "transcript_redaction_failed", "message": "no"}

# Each up frame beside the members its JSON holds, ``v`` and ``type`` apart.
UP: list[tuple[UpFrame, dict[str, Any]]] = [
    (
        HelloFrame(engine_id="e", sdk_version="0.2.187", state="idle", unanswered=[]),
        {"engine_id": "e", "sdk_version": "0.2.187", "state": "idle", "unanswered": []},
    ),
    (
        HelloFrame(engine_id="e", sdk_version="0.2.187", state="mid_turn", turn=3, unanswered=["e/4"]),
        {"engine_id": "e", "sdk_version": "0.2.187", "state": "mid_turn", "turn": 3, "unanswered": ["e/4"]},
    ),
    (
        EventFrame(seq=1, turn=3, event=EngineEvent(name="message.delta", data={"text": "a"})),
        {"seq": 1, "turn": 3, "event": {"name": "message.delta", "data": {"text": "a"}}},
    ),
    (
        EventFrame(seq=1, turn=3, work_id="w", event=EngineEvent(name="message.delta", data={"text": "a"})),
        {"seq": 1, "turn": 3, "work_id": "w", "event": {"name": "message.delta", "data": {"text": "a"}}},
    ),
    (
        AskFrame(seq=2, turn=3, question="Which?", answer_format="text"),
        {"seq": 2, "turn": 3, "question": "Which?", "answer_format": "text"},
    ),
    (
        AskFrame(
            seq=2,
            turn=3,
            work_id="w",
            question="Which?",
            answer_format="form",
            options=["a", "b"],
            schema={"type": "object"},
        ),
        {
            "seq": 2,
            "turn": 3,
            "work_id": "w",
            "question": "Which?",
            "answer_format": "form",
            "options": ["a", "b"],
            "schema": {"type": "object"},
        },
    ),
    (
        AskFrame(
            seq=2,
            turn=3,
            question=ToolPermission(
                tool_name="mcp__tai42__db_read",
                platform_tool="db.read",
                tool_input={"id": "a"},
                reason="a rule",
                blocked_path=None,
            ),
            answer_format="form",
        ),
        {
            "seq": 2,
            "turn": 3,
            "question": {
                "tool_name": "mcp__tai42__db_read",
                "platform_tool": "db.read",
                "tool_input": {"id": "a"},
                "reason": "a rule",
                "blocked_path": None,
            },
            "answer_format": "form",
        },
    ),
    (
        CallFrame(seq=3, turn=3, work_id="w", call_id="c", name="status", arguments={"a": 1}),
        {"seq": 3, "turn": 3, "work_id": "w", "call_id": "c", "name": "status", "arguments": {"a": 1}},
    ),
    (EngineTurnFrame(seq=4, kind="peer"), {"seq": 4, "kind": "peer"}),
    (EngineTurnFrame(seq=4, kind=None), {"seq": 4, "kind": None}),
    (DescribeFrame(seq=5, name="status"), {"seq": 5, "name": "status"}),
    (
        FiguresFrame(seq=6, turn=3, input_tokens=10, output_tokens=2, cost_usd=0.5),
        {"seq": 6, "turn": 3, "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.5},
    ),
    (
        FiguresFrame(seq=6, turn=3, input_tokens=None, output_tokens=None, cost_usd=None),
        {"seq": 6, "turn": 3, "input_tokens": None, "output_tokens": None, "cost_usd": None},
    ),
    (TurnDoneFrame(seq=7, turn=3), {"seq": 7, "turn": 3}),
    (TurnDoneFrame(seq=7, turn=3, origin_kind=None), {"seq": 7, "turn": 3, "origin_kind": None}),
    (TurnDoneFrame(seq=7, turn=3, origin_kind="peer"), {"seq": 7, "turn": 3, "origin_kind": "peer"}),
    (
        FailFrame(seq=8, code="resume_failed", message="no conversation found"),
        {"seq": 8, "code": "resume_failed", "message": "no conversation found"},
    ),
    (TakenFrame(id="d1"), {"id": "d1"}),
    (RewindResultFrame(id="d5", files_restored=False), {"id": "d5", "files_restored": False}),
    (
        RewindResultFrame(id="d5", error=FrameError(code="rewind_refused", message="no")),
        {"id": "d5", "error": {"code": "rewind_refused", "message": "no"}},
    ),
    (ShutdownResultFrame(id="d6", ok=True), {"id": "d6", "ok": True}),
    (
        ShutdownResultFrame(id="d6", errors=[FrameError(code="transcript_redaction_failed", message="no")]),
        {"id": "d6", "errors": [FAILURE]},
    ),
    (RelayEndFrame(), {}),
    (FatalFrame(message="ValueError: no"), {"message": "ValueError: no"}),
]


def _stream(data: bytes, *, limit: int = 65536) -> asyncio.StreamReader:
    stream = asyncio.StreamReader(limit=limit)
    stream.feed_data(data)
    stream.feed_eof()
    return stream


def _store_nothing(path: str, data: bytes) -> None:
    raise AssertionError(f"spilled {len(data)} bytes to {path}")


def _down(data: bytes) -> DownFrame | None:
    async def read() -> DownFrame | None:
        return await read_down_frame(_stream(data))

    return asyncio.run(read())


def _up(data: bytes, *, bound: int = BOUND, fetch: Callable[[str], Awaitable[bytes]] = fetch_nothing) -> UpFrame | None:
    async def read() -> UpFrame | None:
        return await read_up_frame(_stream(data), max_body_bytes=bound, fetch=fetch)

    return asyncio.run(read())


def _body(written: bytes) -> dict[str, Any]:
    length, _, body = written.partition(b"\n")
    assert length == str(len(body)).encode()
    return json.loads(body)


def _frame(**members: Any) -> bytes:
    return frame_bytes(json.dumps({"v": 2, **members}).encode())


class _Workspace:
    """The files of a workspace, as the writer stores them and the reader fetches them."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def store(self, path: str, data: bytes) -> None:
        self.files[path] = data

    async def fetch(self, path: str) -> bytes:
        return self.files[path]


# --- every frame, written and read back -----------------------------------------------------


@pytest.mark.parametrize(("frame", "members"), DOWN, ids=lambda value: getattr(value, "type", ""))
def test_every_down_frame_is_written_with_its_members_and_read_back(frame: DownFrame, members: dict[str, Any]) -> None:
    written = write_down_frame(frame)
    assert _body(written) == {"v": 2, "type": frame.type, **members}
    assert _down(written) == frame


@pytest.mark.parametrize(("frame", "members"), UP, ids=lambda value: getattr(value, "type", ""))
def test_every_up_frame_is_written_with_its_members_and_read_back(frame: UpFrame, members: dict[str, Any]) -> None:
    written = write_up_frame(frame, max_body_bytes=BOUND, store=_store_nothing)
    assert _body(written) == {"v": 2, "type": frame.type, **members}
    assert _up(written) == frame


def test_the_frames_above_are_every_frame() -> None:
    assert {type(frame) for frame, _ in DOWN} == set(get_args(DownFrame))
    assert {type(frame) for frame, _ in UP} == set(get_args(UpFrame))


def test_frames_follow_each_other_on_one_stream() -> None:
    async def read() -> list[DownFrame | None]:
        stream = _stream(write_down_frame(AckFrame(seq=1)) + write_down_frame(AckFrame(seq=2)))
        return [await read_down_frame(stream) for _ in range(3)]

    assert asyncio.run(read()) == [AckFrame(seq=1), AckFrame(seq=2), None]


def test_a_frame_is_read_from_the_pieces_it_arrives_in() -> None:
    async def read() -> DownFrame | None:
        stream = asyncio.StreamReader()
        reading = asyncio.create_task(read_down_frame(stream))
        for byte in write_down_frame(AckFrame(seq=1)):
            stream.feed_data(bytes([byte]))
            await asyncio.sleep(0)
        return await reading

    assert asyncio.run(read()) == AckFrame(seq=1)


def test_a_frame_id_is_the_engine_life_and_the_seq() -> None:
    assert frame_id("e", 7) == "e/7"
    assert split_frame_id("e/7") == ("e", 7)


@pytest.mark.parametrize("value", ["", "e", "/7", "e/", "e/-1", "e/x", "e/²"])
def test_a_malformed_frame_id_is_the_fault(value: str) -> None:
    with pytest.raises(ProtocolFault) as fault:
        split_frame_id(value)
    assert str(fault.value) == f"not a frame id: {value}"


# --- the bound and the spill ----------------------------------------------------------------


def _text_event(body_bytes: int) -> EventFrame:
    """An event whose written body is ``body_bytes`` long."""
    bare = EventFrame(seq=9, turn=3, event=EngineEvent(name="message.final", data={"text": ""}))
    written = write_up_frame(bare, max_body_bytes=BOUND, store=_store_nothing)
    padding = body_bytes - len(written.partition(b"\n")[2])
    return EventFrame(seq=9, turn=3, event=EngineEvent(name="message.final", data={"text": "x" * padding}))


@pytest.mark.parametrize("size", [BOUND - 1, BOUND])
def test_a_body_up_to_the_bound_is_written_inline_and_read(size: int) -> None:
    frame = _text_event(size)
    written = write_up_frame(frame, max_body_bytes=BOUND, store=_store_nothing)
    assert written.startswith(b"%d\n" % size)
    assert _up(written) == frame


def test_a_body_over_the_bound_spills_its_payload_and_is_read_whole() -> None:
    frame = _text_event(BOUND + 1)
    workspace = _Workspace()
    written = write_up_frame(frame, max_body_bytes=BOUND, store=workspace.store)
    payload = json.dumps(frame.event.data, separators=(",", ":")).encode()
    assert workspace.files == {".outbox/3/frames/9": payload}
    assert _body(written) == {
        "v": 2,
        "type": "event",
        "seq": 9,
        "turn": 3,
        "event": {"name": "message.final"},
        "spilled": {"member": "event.data", "path": ".outbox/3/frames/9", "bytes": len(payload)},
    }
    assert _up(written, fetch=workspace.fetch) == frame


@pytest.mark.parametrize(
    ("frame", "member"),
    [
        (
            EventFrame(
                seq=9,
                turn=3,
                event=EngineEvent(
                    name="message.final", data={"text": "x" * (BOUND // 2 + 1), "structured": "y" * (BOUND // 2 + 1)}
                ),
            ),
            "event.data",
        ),
        (
            EventFrame(
                seq=9,
                turn=3,
                event=EngineEvent(
                    name="tool.call", data={"call_id": "c", "name": "Write", "arguments": {"content": "x" * BOUND}}
                ),
            ),
            "event.data",
        ),
        (
            CallFrame(seq=9, turn=3, work_id="w", call_id="c", name="status", arguments={"a": "x" * BOUND}),
            "arguments",
        ),
        (
            AskFrame(seq=9, turn=3, question="x" * BOUND, answer_format="form", schema={"type": "object"}),
            "question",
        ),
        (
            AskFrame(
                seq=9,
                turn=3,
                question=ToolPermission(
                    tool_name="Write",
                    platform_tool=None,
                    tool_input={"content": "x" * BOUND},
                    reason=None,
                    blocked_path=None,
                ),
                answer_format="form",
            ),
            "question",
        ),
    ],
    ids=["two-members-over-half", "an-engine-tool-call", "a-call", "an-ask", "a-permission-ask"],
)
def test_each_payload_is_spilled_whole(frame: UpFrame, member: str) -> None:
    workspace = _Workspace()
    written = write_up_frame(frame, max_body_bytes=BOUND, store=workspace.store)
    assert _body(written)["spilled"]["member"] == member
    assert len(written) < 1024
    assert _up(written, fetch=workspace.fetch) == frame


def test_a_frame_with_no_payload_member_is_written_over_the_bound_and_refused_by_the_reader() -> None:
    written = write_up_frame(FatalFrame(message="x" * 100), max_body_bytes=64, store=_store_nothing)
    with pytest.raises(ProtocolFault, match="over the bound of 64 bytes"):
        _up(written, bound=64)


def test_an_up_length_over_the_bound_is_the_fault_before_any_body_is_read() -> None:
    async def read() -> None:
        stream = asyncio.StreamReader()
        stream.feed_data(b"262145\n")
        await read_up_frame(stream, max_body_bytes=BOUND, fetch=fetch_nothing)

    with pytest.raises(ProtocolFault) as fault:
        asyncio.run(asyncio.wait_for(read(), timeout=DEADLINE_SECONDS))
    assert str(fault.value) == "a frame's length over the bound of 262144 bytes: 262145"
    assert fault.value.read == b"262145\n"


def test_a_down_frame_of_any_size_is_read_whole() -> None:
    frame = CallResultFrame(call_id="c", ok=True, result="x" * (4 * BOUND))
    assert _down(write_down_frame(frame)) == frame


def test_a_store_that_raises_is_raised_to_the_writer() -> None:
    def store(path: str, data: bytes) -> None:
        raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space left on device"):
        write_up_frame(_text_event(BOUND + 1), max_body_bytes=BOUND, store=store)


# --- a spilled file that does not give the payload back -------------------------------------

SPILLED = {"member": "arguments", "path": ".outbox/3/frames/9", "bytes": 2}
SPILLED_CALL = {"type": "call", "seq": 9, "turn": 3, "call_id": "c", "name": "status"}


def test_a_fetch_that_raises_is_the_fault_with_its_cause() -> None:
    async def fetch(path: str) -> bytes:
        raise FileNotFoundError(f"sandbox file {path!r} not found")

    with pytest.raises(ProtocolFault) as fault:
        _up(_frame(**SPILLED_CALL, spilled=SPILLED), fetch=fetch)
    assert str(fault.value) == (
        "the spilled file .outbox/3/frames/9 could not be read: "
        "FileNotFoundError: sandbox file '.outbox/3/frames/9' not found"
    )
    assert isinstance(fault.value.__cause__, FileNotFoundError)


def test_a_cancelled_fetch_is_no_fault() -> None:
    async def fetch(path: str) -> bytes:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        _up(_frame(**SPILLED_CALL, spilled=SPILLED), fetch=fetch)


@pytest.mark.parametrize(
    ("content", "fault"),
    [
        (b"{", "the spilled file .outbox/3/frames/9 holds 1 byte, not 2"),
        (b'{"a":1}', "the spilled file .outbox/3/frames/9 holds 7 bytes, not 2"),
        (b"{]", "the spilled file .outbox/3/frames/9 is not JSON, "),
        (b"[]", "a malformed frame, call.arguments is not dict"),
    ],
)
def test_a_file_that_is_not_the_payload_is_the_fault(content: bytes, fault: str) -> None:
    async def fetch(path: str) -> bytes:
        return content

    with pytest.raises(ProtocolFault) as raised:
        _up(_frame(**SPILLED_CALL, spilled=SPILLED), fetch=fetch)
    assert str(raised.value).startswith(fault)


@pytest.mark.parametrize(
    ("members", "fault"),
    [
        ({**SPILLED_CALL, "spilled": None}, "spilled is not Spilled"),
        ({**SPILLED_CALL, "spilled": {"member": "arguments", "path": "p"}}, "spilled lacks bytes"),
        ({**SPILLED_CALL, "spilled": {**SPILLED, "member": "name"}}, "it spills name where arguments belongs"),
        ({**SPILLED_CALL, "arguments": {}, "spilled": SPILLED}, "it has no empty place for its spilled arguments"),
        (
            {"type": "event", "seq": 9, "turn": 3, "event": "x", "spilled": {**SPILLED, "member": "event.data"}},
            "it has no empty place for its spilled event.data",
        ),
        ({"type": "fatal", "message": "x", "spilled": SPILLED}, "fatal has no member spilled"),
    ],
)
def test_a_malformed_spill_is_the_fault(members: dict[str, Any], fault: str) -> None:
    with pytest.raises(ProtocolFault) as raised:
        _up(_frame(**members))
    body = json.dumps({"v": 2, **members})
    assert str(raised.value) == f"a malformed frame, {fault}: {body}"


# --- the faults of the framing and the table ------------------------------------------------


@pytest.mark.parametrize(
    ("data", "text"),
    [
        (b"\n{}", "a malformed length line: "),
        (b"x1\n{}", "a malformed length line: x1"),
        (b"-1\n{}", "a malformed length line: -1"),
        (b" 2\n{}", "a malformed length line:  2"),
        (b"2\r\n{}", "a malformed length line: 2\r"),
        (b"\xff\n", "a malformed length line: \\xff"),
        (b"Traceback", "a malformed length line: Traceback"),
        (b"1" * 5000 + b"\n", "a malformed length line: " + "1" * 5000),
        (b"3\n{]}", "a frame's body is not JSON, Expecting property name enclosed in double quotes: "),
        (b"1\n\xff", "a frame's body is not JSON, 'utf-8' codec can't decode byte 0xff"),
        (b'15\n{"v":2,"a":NaN}', "a frame's body is not JSON, NaN is not JSON: "),
        (b"2\n[]", "a frame's body is not a JSON object: []"),
        (b"2\n{}", "a frame of version None, not 2: {}"),
        (b'7\n{"v":1}', 'a frame of version 1, not 2: {"v":1}'),
        (b'9\n{"v":2.0}', 'a frame of version 2.0, not 2: {"v":2.0}'),
        (b'9\n{"v":"2"}', 'a frame of version \'2\', not 2: {"v":"2"}'),
        (b'7\n{"v":2}', 'a frame of unknown type None: {"v":2}'),
        (b'19\n{"v":2,"type":"no"}', 'a frame of unknown type \'no\': {"v":2,"type":"no"}'),
        (b'17\n{"v":2,"type":[]}', 'a frame of unknown type []: {"v":2,"type":[]}'),
    ],
)
def test_what_is_no_frame_is_the_fault_in_both_directions(data: bytes, text: str) -> None:
    for read in (_down, _up):
        with pytest.raises(ProtocolFault) as fault:
            read(data)
        assert str(fault.value).startswith(text)


def test_a_length_line_longer_than_the_streams_limit_is_the_fault() -> None:
    async def read() -> None:
        await read_body(_stream(b"x" * 100, limit=10))

    with pytest.raises(ProtocolFault) as fault:
        asyncio.run(read())
    assert fault.value.read == b"x" * 100


def test_a_body_nested_past_the_parsers_depth_is_the_fault() -> None:
    with pytest.raises(ProtocolFault, match="nested too deep"):
        _down(frame_bytes(b"[" * 200_000))


@pytest.mark.parametrize("data", [b"", b"12", b'12\n{"v":2'])
def test_a_stream_that_ends_before_a_whole_frame_has_no_frame(data: bytes) -> None:
    assert _down(data) is None
    assert _up(data) is None


@pytest.mark.parametrize(
    ("members", "fault"),
    [
        ({"type": "ack"}, "ack lacks seq"),
        ({"type": "ack", "seq": 1, "id": "d"}, "ack has no member id"),
        ({"type": "ack", "seq": "1"}, "ack.seq is not int"),
        ({"type": "ack", "seq": True}, "ack.seq is not int"),
        (
            {
                "type": "start",
                "options": {},
                "frame_max_bytes": 1,
                "scrub_transcript": False,
                "log_tail_lines": 1,
                "lock_wait_interval_seconds": 1,
                "event_result_max_bytes": 1,
                "turn_timeout_seconds": 1,
                "exec_timeout_seconds": 1,
            },
            "start lacks remote_control",
        ),
        (
            {"type": "attach", "acknowledged": 1, "turn": None, "asks": [], "held": []},
            "attach.acknowledged is not str and ",
        ),
        (
            {"type": "attach", "acknowledged": None, "turn": None, "asks": [1], "held": []},
            "attach.asks[0] is not RaisedAsk",
        ),
        (
            {"type": "attach", "acknowledged": None, "turn": {"turn": 1}, "asks": [], "held": []},
            "attach.turn lacks frame_id",
        ),
        (
            {"type": "credentials", "id": "d", "signin": {"way": "w"}, "secret": [], "options": {}},
            "credentials.signin lacks label",
        ),
        ({"type": "credentials", "id": "d", "signin": {"setting": "s"}, "options": {}}, "credentials lacks secret"),
        (
            {"type": "credentials", "id": "d", "signin": {"setting": "s"}, "secret": ["A", None], "options": {}},
            "credentials.secret[1] is not str",
        ),
        ({"type": "answer", "id": "d", "ask_id": "a", "outcome": "no"}, "answer.outcome is not typing.Literal["),
        ({"type": "answer", "id": "d", "ask_id": "a", "outcome": "answered"}, "an answer goes with the outcome"),
        ({"type": "answer", "id": "d", "ask_id": "a", "outcome": "withdrawn"}, "a cause goes with the outcome"),
        ({"type": "call_result", "call_id": "c", "ok": True}, "a result goes with a call that is ok"),
        ({"type": "call_result", "call_id": "c", "ok": False}, "an error goes with a call that is not ok"),
        ({"type": "describe_result", "name": "n"}, "a describe_result carries a definition or an error"),
        ({"type": "ask_raised", "seq": 1, "ask_id": "a", "error": "e"}, "an ask_raised carries an ask_id or an error"),
        ({"type": "turn_opened", "seq": 1}, "a turn_opened carries a turn or an error"),
        ({"type": "hello"}, "unknown"),
    ],
)
def test_a_down_frame_the_table_refuses_is_the_fault(members: dict[str, Any], fault: str) -> None:
    prefix = "a frame of unknown type 'hello'" if fault == "unknown" else f"a malformed frame, {fault}"
    with pytest.raises(ProtocolFault) as raised:
        _down(_frame(**members))
    assert str(raised.value).startswith(prefix)
    assert str(raised.value).endswith(f": {json.dumps({'v': 2, **members})}")


@pytest.mark.parametrize(
    ("members", "fault"),
    [
        (
            {"type": "hello", "engine_id": "e", "sdk_version": "1", "state": "idle", "turn": 1, "unanswered": []},
            "a turn goes with the state mid_turn",
        ),
        ({"type": "fail", "seq": 1, "message": "no"}, "fail lacks code"),
        ({"type": "fail", "seq": 1, "code": "resume_failed"}, "fail lacks message"),
        ({"type": "fail", "code": "resume_failed", "message": "no"}, "fail lacks seq"),
        ({"type": "rewind_result", "id": "d"}, "a rewind_result carries files_restored or an error"),
        ({"type": "shutdown_result", "id": "d"}, "a shutdown_result carries ok or errors"),
        ({"type": "shutdown_result", "id": "d", "ok": False}, "shutdown_result.ok is not typing.Literal[True]"),
        ({"type": "shutdown_result", "id": "d", "ok": 1}, "shutdown_result.ok is not typing.Literal[True]"),
        ({"type": "shutdown_result", "id": "d", "errors": []}, "a shutdown_result's errors name at least one"),
        (
            {"type": "figures", "seq": 1, "turn": 1, "input_tokens": 1, "output_tokens": 1, "cost_usd": True},
            "figures.cost_usd is not float and figures.cost_usd is not null",
        ),
        ({"type": "event", "seq": 1, "turn": 1, "event": {"name": "n"}}, "event.event lacks data"),
        ({"type": "turn_done", "seq": 1, "turn": 1, "origin_kind": 1}, "turn_done.origin_kind is not str and "),
    ],
)
def test_an_up_frame_the_table_refuses_is_the_fault(members: dict[str, Any], fault: str) -> None:
    with pytest.raises(ProtocolFault) as raised:
        _up(_frame(**members))
    assert str(raised.value).startswith(f"a malformed frame, {fault}")
    assert str(raised.value).endswith(f": {json.dumps({'v': 2, **members})}")


def test_a_value_json_cannot_hold_is_refused_by_the_writer() -> None:
    with pytest.raises(ValueError, match="not JSON compliant"):
        write_down_frame(CallResultFrame(call_id="c", ok=True, result=float("nan")))
