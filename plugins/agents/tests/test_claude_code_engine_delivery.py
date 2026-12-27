"""The daemon's delivery rule: what is kept, what each acknowledgement drops, and what a new connection is presented."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import re
import shutil
import signal
import stat
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn

import pytest

from tai42_agents.claude_code.engine.codec import ProtocolFault, read_up_frame, write_down_frame
from tai42_agents.claude_code.engine.delivery import (
    Acknowledged,
    Acknowledgement,
    Delivery,
    NumberedFrame,
    Reply,
    SpillBlockedError,
    SpillRemovalError,
    remove_left_spills,
)
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FiguresFrame,
    HelloFrame,
    InterruptFrame,
    KeptDownFrame,
    OpenTurn,
    RaisedAsk,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnInput,
    TurnOpenedFrame,
    UpFrame,
)

from ._refused_removal import refuse_to_remove
from ._waits import DEADLINE_SECONDS, let_run

BOUND = 400
LIFE = "life-1"
HELLO = HelloFrame(engine_id=LIFE, sdk_version="0.2.187", state="idle", unanswered=[])
NOTHING_LOGGED = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])


class Connection:
    """The bytes written to one connection, read back as the holder reads them."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace
        self._written = b""

    def write(self, data: bytes) -> None:
        self._written += data

    def frames(self) -> list[UpFrame]:
        """Every frame written since the last call."""
        data, self._written = self._written, b""
        return asyncio.run(self._read(data))

    async def _read(self, data: bytes) -> list[UpFrame]:
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        frames = []
        while (frame := await read_up_frame(stream, max_body_bytes=BOUND, fetch=self._fetch)) is not None:
            frames.append(frame)
        return frames

    async def _fetch(self, path: str) -> bytes:
        return (self._workspace / path).read_bytes()


@pytest.fixture
def delivery(tmp_path: Path) -> Delivery:
    return Delivery(engine_id=LIFE, max_body_bytes=BOUND, workspace=tmp_path)


@pytest.fixture
def connection(delivery: Delivery, tmp_path: Path) -> Connection:
    """A first connection, its ``hello`` read."""
    connection = Connection(tmp_path)
    delivery.attach(NOTHING_LOGGED)
    delivery.present(HELLO, connection.write)
    assert connection.frames() == [HELLO]
    return connection


def presented(delivery: Delivery, workspace: Path) -> list[UpFrame]:
    """What a new connection is presented after its ``hello``."""
    connection = Connection(workspace)
    delivery.present(HELLO, connection.write)
    hello, *frames = connection.frames()
    assert hello == HELLO
    return frames


def event(text: str = "hi", turn: int = 1) -> Callable[[int], EventFrame]:
    return lambda seq: EventFrame(seq=seq, turn=turn, event=EngineEvent(name="message.delta", data={"text": text}))


def ask(seq: int) -> AskFrame:
    return AskFrame(seq=seq, turn=1, question="Which?", answer_format="text")


def call(call_id: str, value: str = "v") -> Callable[[int], CallFrame]:
    return lambda seq: CallFrame(seq=seq, turn=1, call_id=call_id, name="lookup", arguments={"key": value})


def describe(name: str) -> Callable[[int], DescribeFrame]:
    return lambda seq: DescribeFrame(seq=seq, name=name)


def engine_turn(seq: int) -> EngineTurnFrame:
    return EngineTurnFrame(seq=seq, kind="peer")


def figures(turn: int) -> Callable[[int], FiguresFrame]:
    return lambda seq: FiguresFrame(seq=seq, turn=turn, input_tokens=1, output_tokens=2, cost_usd=0.5)


def turn_done(turn: int) -> Callable[[int], TurnDoneFrame]:
    return lambda seq: TurnDoneFrame(seq=seq, turn=turn)


def fail(seq: int) -> FailFrame:
    return FailFrame(seq=seq, code="resume_failed", message="No conversation found")


def turn_frame(id_: str) -> TurnFrame:
    return TurnFrame(id=id_, turn=2, input=TurnInput(text="go", attachments=[], unseen=[]), reach=[])


# --- Sending --------------------------------------------------------------------------------


def test_each_sent_frame_takes_the_next_seq_and_reaches_the_connection(
    delivery: Delivery, connection: Connection
) -> None:
    sent = [delivery.send(event()), delivery.send(ask), delivery.send(fail)]

    assert [frame.seq for frame in sent] == [1, 2, 3]
    assert connection.frames() == sent


def test_a_frame_sent_with_no_connection_is_presented_on_the_next_one(delivery: Delivery, tmp_path: Path) -> None:
    sent = delivery.send(event())

    assert presented(delivery, tmp_path) == [sent]


def test_a_frame_sent_after_the_connection_ended_is_not_written_to_it(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    delivery.disconnect()
    sent = delivery.send(event())

    assert connection.frames() == []
    assert presented(delivery, tmp_path) == [sent]


def test_a_frame_that_cannot_be_built_takes_no_seq(delivery: Delivery, tmp_path: Path) -> None:
    def refuse(seq: int) -> EventFrame:
        raise ValueError(f"no frame {seq}")

    with pytest.raises(ValueError, match=r"^no frame 1$"):
        delivery.send(refuse)

    assert delivery.send(event()).seq == 1


def refuse_to_write(data: bytes) -> None:
    raise RuntimeError("the connection takes nothing")


@pytest.mark.parametrize("connected", [True, False])
def test_a_frame_that_is_no_json_raises_to_its_sender_and_is_never_presented(
    delivery: Delivery, tmp_path: Path, connected: bool
) -> None:
    connection = Connection(tmp_path)
    if connected:
        delivery.present(HELLO, connection.write)

    with pytest.raises(ValueError, match=r"^Out of range float values are not JSON compliant: nan$"):
        delivery.send(
            lambda seq: CallFrame(seq=seq, turn=1, call_id="c-1", name="lookup", arguments={"n": float("nan")})
        )

    assert connection.frames() == ([HELLO] if connected else [])
    sent = delivery.send(event())
    assert sent.seq == 1
    assert presented(delivery, tmp_path) == [sent]


def test_a_frame_the_connection_refuses_raises_to_its_sender_and_is_never_presented(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    with pytest.raises(RuntimeError, match=r"^the connection takes nothing$"):
        delivery.present(HELLO, refuse_to_write)
    with pytest.raises(RuntimeError, match=r"^the connection takes nothing$"):
        delivery.send(call("c-1", "y" * BOUND))

    assert not (tmp_path / ".outbox/1/frames/1").exists()
    assert presented(delivery, tmp_path) == []


def test_a_kept_frame_stands_where_its_presenting_raises(delivery: Delivery, tmp_path: Path) -> None:
    sent = delivery.send(call("c-1"))

    with pytest.raises(RuntimeError, match=r"^the connection takes nothing$"):
        delivery.present(HELLO, refuse_to_write)

    assert presented(delivery, tmp_path) == [sent]


def test_a_reply_the_connection_refuses_is_given_where_its_frame_is_sent_again(
    delivery: Delivery, connection: Connection
) -> None:
    interrupt = InterruptFrame(id="d-1", turn=1)
    delivery.take(interrupt)
    with pytest.raises(RuntimeError, match=r"^the connection takes nothing$"):
        delivery.present(HELLO, refuse_to_write)
    with pytest.raises(RuntimeError, match=r"^the connection takes nothing$"):
        delivery.reply(TakenFrame(id="d-1"))

    delivery.present(HELLO, connection.write)
    assert delivery.take(interrupt) is False
    assert connection.frames() == [HELLO, TakenFrame(id="d-1")]


# --- Acknowledging --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("build", "answer"),
    [
        (event(), AckFrame(seq=1)),
        (turn_done(1), AckFrame(seq=1)),
        (fail, AckFrame(seq=1)),
        (call("c-1"), CallResultFrame(call_id="c-1", ok=True, result="r")),
        (call("c-1"), CallResultFrame(call_id="c-1", ok=False, error="refused")),
        (describe("lookup"), DescribeResultFrame(name="lookup", definition={})),
        (describe("lookup"), DescribeResultFrame(name="lookup", error="unknown")),
        (ask, AskRaisedFrame(seq=1, ask_id="a-1")),
        (ask, AskRaisedFrame(seq=1, error="work w is not open")),
        (engine_turn, TurnOpenedFrame(seq=1, turn=4)),
        (engine_turn, TurnOpenedFrame(seq=1, error="turn 3 ran")),
    ],
)
def test_each_frame_is_kept_until_its_own_acknowledgement(
    delivery: Delivery, tmp_path: Path, build: Callable[[int], NumberedFrame], answer: Acknowledgement
) -> None:
    sent = delivery.send(build)
    assert presented(delivery, tmp_path) == [sent]

    assert delivery.acknowledge(answer) == Acknowledged(frame=sent, by=answer)

    assert presented(delivery, tmp_path) == []
    assert delivery.acknowledge(answer) is None


def test_a_result_answers_the_call_and_the_describe_it_names_alone(delivery: Delivery, tmp_path: Path) -> None:
    builds = [call("c-1"), call("c-2"), describe("one"), describe("two")]
    first_call, _, first_describe, _ = [delivery.send(build) for build in builds]

    delivery.acknowledge(CallResultFrame(call_id="c-2", ok=True, result=None))
    delivery.acknowledge(DescribeResultFrame(name="two", definition={}))

    assert presented(delivery, tmp_path) == [first_call, first_describe]


def test_a_turns_figures_leave_with_its_turn_done(delivery: Delivery, tmp_path: Path) -> None:
    delivery.send(figures(1))
    delivery.send(figures(1))
    done = delivery.send(turn_done(1))
    next_figures = delivery.send(figures(2))

    assert delivery.acknowledge(AckFrame(seq=3)) == Acknowledged(frame=done, by=AckFrame(seq=3))

    assert presented(delivery, tmp_path) == [next_figures]


@pytest.mark.parametrize(
    ("build", "answer", "fault"),
    [
        (call("c-1"), AckFrame(seq=1), "ack does not answer frame 1, which is call"),
        (figures(1), AckFrame(seq=1), "ack does not answer frame 1, which is figures"),
        (event(), AskRaisedFrame(seq=1, ask_id="a-1"), "ask_raised does not answer frame 1, which is event"),
        (ask, TurnOpenedFrame(seq=1, turn=2), "turn_opened does not answer frame 1, which is ask"),
    ],
)
def test_an_acknowledgement_of_another_kind_of_frame_is_a_fault(
    delivery: Delivery, tmp_path: Path, build: Callable[[int], NumberedFrame], answer: Acknowledgement, fault: str
) -> None:
    sent = delivery.send(build)

    with pytest.raises(ProtocolFault) as raised:
        delivery.acknowledge(answer)

    assert str(raised.value) == f"{fault}: {write_down_frame(answer).decode()}"
    assert presented(delivery, tmp_path) == [sent]


def test_the_wait_ends_once_no_frame_is_kept(delivery: Delivery) -> None:
    async def scenario() -> None:
        await delivery.wait_until_acknowledged()
        delivery.send(event())
        delivery.send(event())
        waiting = asyncio.create_task(delivery.wait_until_acknowledged())

        await asyncio.sleep(0)
        delivery.acknowledge(AckFrame(seq=1))
        await asyncio.sleep(0)
        assert not waiting.done()

        # A frame sent before the waiter runs again is waited for too.
        delivery.acknowledge(AckFrame(seq=2))
        delivery.send(event())
        await let_run(2)
        assert not waiting.done()

        delivery.acknowledge(AckFrame(seq=3))
        await asyncio.wait_for(waiting, timeout=DEADLINE_SECONDS)

    asyncio.run(scenario())


def test_a_dropped_engine_turn_is_neither_presented_nor_waited_for(delivery: Delivery, tmp_path: Path) -> None:
    delivery.drop_engine_turn()
    delivery.send(engine_turn)
    kept = delivery.send(turn_done(1))

    delivery.drop_engine_turn()

    assert presented(delivery, tmp_path) == [kept]
    assert delivery.acknowledge(TurnOpenedFrame(seq=1, turn=2)) is None
    delivery.acknowledge(AckFrame(seq=kept.seq))
    asyncio.run(asyncio.wait_for(delivery.wait_until_acknowledged(), timeout=DEADLINE_SECONDS))
    assert delivery.acknowledge(TurnOpenedFrame(seq=1, turn=2)) is None


def test_dropped_requests_are_neither_presented_nor_waited_for(delivery: Delivery, tmp_path: Path) -> None:
    requests = [delivery.send(build) for build in (call("c-1"), ask, describe("lookup"), engine_turn)]
    kept = [delivery.send(build) for build in (event(), figures(1), turn_done(1), fail)]

    delivery.drop_requests()

    assert presented(delivery, tmp_path) == kept
    # An answer that was on its way answers nothing.
    assert delivery.acknowledge(CallResultFrame(call_id="c-1", ok=True, result=None)) is None
    assert delivery.acknowledge(AskRaisedFrame(seq=requests[1].seq, ask_id="a-1")) is None
    for frame in (kept[0], kept[2], kept[3]):
        delivery.acknowledge(AckFrame(seq=frame.seq))
    asyncio.run(asyncio.wait_for(delivery.wait_until_acknowledged(), timeout=DEADLINE_SECONDS))


# --- A new connection -----------------------------------------------------------------------


def test_a_new_connection_is_presented_hello_and_every_kept_frame_in_seq_order(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    builds = [event(), call("c-1"), ask, describe("lookup"), engine_turn, figures(1), turn_done(1), fail, event()]
    sent = [delivery.send(build) for build in builds]

    assert delivery.attach(NOTHING_LOGGED) == []

    assert presented(delivery, tmp_path) == sent


def test_the_connection_before_is_written_to_no_more_once_another_attaches(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    delivery.attach(NOTHING_LOGGED)
    sent = delivery.send(event())
    delivery.reply(TakenFrame(id="d-1"))

    assert connection.frames() == []
    assert presented(delivery, tmp_path) == [sent]


def test_attach_drops_the_events_and_the_turn_done_the_log_holds(delivery: Delivery, tmp_path: Path) -> None:
    logged_event = delivery.send(event())
    kept = [delivery.send(build) for build in (call("c-1"), describe("lookup"), engine_turn, ask, fail)]
    delivery.send(figures(1))
    logged_done = delivery.send(turn_done(1))
    newest = delivery.send(event(turn=2))
    kept += [delivery.send(build) for build in (event(turn=2), figures(2), turn_done(2))]

    acknowledged = delivery.attach(AttachFrame(acknowledged=f"{LIFE}/{newest.seq}", turn=None, asks=[], held=[]))

    assert acknowledged == [
        Acknowledged(frame=frame, by=AckFrame(seq=frame.seq)) for frame in (logged_event, logged_done, newest)
    ]
    assert presented(delivery, tmp_path) == kept


def test_attach_keeps_the_figures_of_a_turn_whose_turn_done_is_not_logged(delivery: Delivery, tmp_path: Path) -> None:
    mid_turn = delivery.send(figures(1))
    logged = delivery.send(event())
    done = delivery.send(turn_done(1))

    delivery.attach(AttachFrame(acknowledged=f"{LIFE}/{logged.seq}", turn=None, asks=[], held=[]))

    assert presented(delivery, tmp_path) == [mid_turn, done]


def test_attach_takes_the_handed_turn_as_the_engine_turns_answer(delivery: Delivery, tmp_path: Path) -> None:
    sent = delivery.send(engine_turn)
    handed = AttachFrame(acknowledged=f"{LIFE}/1", turn=OpenTurn(turn=7, frame_id=f"{LIFE}/1"), asks=[], held=[])

    assert delivery.attach(handed) == [Acknowledged(frame=sent, by=TurnOpenedFrame(seq=1, turn=7))]

    assert presented(delivery, tmp_path) == []
    assert delivery.attach(handed) == []


def test_attach_takes_a_logged_ask_as_raised_and_presents_the_others(delivery: Delivery, tmp_path: Path) -> None:
    raised, unraised = delivery.send(ask), delivery.send(ask)
    handed = AttachFrame(
        acknowledged=f"{LIFE}/1",
        turn=OpenTurn(turn=1, frame_id=None),
        asks=[RaisedAsk(frame_id=f"{LIFE}/1", ask_id="a")],
        held=[],
    )

    assert delivery.attach(handed) == [Acknowledged(frame=raised, by=AskRaisedFrame(seq=1, ask_id="a"))]

    assert presented(delivery, tmp_path) == [unraised]


def test_attach_naming_another_engine_life_drops_nothing(delivery: Delivery, tmp_path: Path) -> None:
    sent = [delivery.send(build) for build in (event(), engine_turn, ask)]
    other = AttachFrame(
        acknowledged="life-0/9",
        turn=OpenTurn(turn=1, frame_id="life-0/2"),
        asks=[RaisedAsk(frame_id="life-0/3", ask_id="a-1")],
        held=[],
    )

    assert delivery.attach(other) == []

    assert presented(delivery, tmp_path) == sent


def test_attach_keeps_a_frame_the_holder_has_and_presents_the_others(delivery: Delivery, tmp_path: Path) -> None:
    held, other = delivery.send(call("c-1")), delivery.send(call("c-2"))

    assert delivery.attach(replace(NOTHING_LOGGED, held=[f"{LIFE}/{held.seq}"])) == []

    assert presented(delivery, tmp_path) == [other]
    result = CallResultFrame(call_id="c-1", ok=True, result=1)
    assert delivery.acknowledge(result) == Acknowledged(frame=held, by=result)


@pytest.mark.parametrize("held", [["life-0/1"], []], ids=["another life's", "none"])
def test_attach_presents_a_frame_its_holder_does_not_have(delivery: Delivery, tmp_path: Path, held: list[str]) -> None:
    sent = delivery.send(call("c-1"))
    delivery.attach(replace(NOTHING_LOGGED, held=[f"{LIFE}/{sent.seq}"]))

    delivery.attach(replace(NOTHING_LOGGED, held=held))

    assert presented(delivery, tmp_path) == [sent]


def test_the_held_frames_unanswered_are_those_still_kept_when_the_attach_was_read(delivery: Delivery) -> None:
    for build in (call("c-1"), call("c-2"), ask, ask):
        delivery.send(build)
    delivery.acknowledge(CallResultFrame(call_id="c-1", ok=True, result=1))
    held = [f"{LIFE}/1", f"{LIFE}/2", f"{LIFE}/3", "life-0/4"]

    delivery.attach(replace(NOTHING_LOGGED, asks=[RaisedAsk(frame_id=f"{LIFE}/3", ask_id="a")], held=held))

    assert delivery.unanswered() == [f"{LIFE}/2"]
    delivery.attach(NOTHING_LOGGED)
    assert delivery.unanswered() == []


def test_attach_with_what_is_no_frame_id_is_a_fault(delivery: Delivery) -> None:
    with pytest.raises(ProtocolFault, match=r"^not a frame id: nine$"):
        delivery.attach(AttachFrame(acknowledged="nine", turn=None, asks=[], held=[]))


def test_attach_handing_a_turn_for_another_kind_of_frame_is_a_fault(delivery: Delivery) -> None:
    delivery.send(ask)
    handed = AttachFrame(acknowledged=None, turn=OpenTurn(turn=7, frame_id=f"{LIFE}/1"), asks=[], held=[])

    with pytest.raises(ProtocolFault) as raised:
        delivery.attach(handed)

    fault = "turn_opened does not answer frame 1, which is ask"
    assert str(raised.value) == f"{fault}: {write_down_frame(handed).decode()}"


# --- The spilled file -----------------------------------------------------------------------


def test_what_an_ended_engine_spilled_is_removed_and_nothing_beside_it(delivery: Delivery, tmp_path: Path) -> None:
    for turn in (1, 2):
        delivery.send(event("x" * BOUND, turn=turn))
    of_a_work = tmp_path / ".outbox/1/a-work"
    of_a_work.write_text("a result")
    named_alike = tmp_path / ".outbox/frames"
    named_alike.write_text("a file")

    remove_left_spills(tmp_path)

    assert sorted((tmp_path / ".outbox").rglob("*")) == [
        tmp_path / ".outbox/1",
        of_a_work,
        tmp_path / ".outbox/2",
        named_alike,
    ]


def test_a_workspace_no_engine_spilled_to_stays_as_it_is(tmp_path: Path) -> None:
    remove_left_spills(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_what_cannot_be_removed_of_an_ended_engines_spills_raises(
    delivery: Delivery, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery.send(event("x" * BOUND))

    refuse_to_remove(monkeypatch, "1")
    with pytest.raises(SpillRemovalError) as raised:
        remove_left_spills(tmp_path)
    assert str(raised.value) == f"PermissionError: [Errno 13] Permission denied: '1' at {tmp_path}/.outbox/1/frames/1"


def test_what_stops_the_ended_engines_spills_being_read_raises_with_its_path(tmp_path: Path) -> None:
    outbox = tmp_path / ".outbox"
    outbox.mkdir()

    def refuse(path: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(os, "listdir", refuse)
        with pytest.raises(SpillRemovalError) as raised:
            remove_left_spills(tmp_path)
    assert str(raised.value) == f"PermissionError: [Errno 13] Permission denied: '{outbox}' at {outbox}"


@pytest.mark.parametrize("link", [".outbox", ".outbox/7", ".outbox/7/frames"])
def test_a_link_on_the_way_to_the_spills_is_the_workspaces_and_stays_with_what_it_leads_to(
    tmp_path: Path, link: str
) -> None:
    persons = tmp_path / "the persons"
    notes = persons / Path(".outbox/7/frames/notes.txt").relative_to(link)
    notes.parent.mkdir(parents=True)
    notes.write_text("mine")
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / link).symlink_to(persons)

    remove_left_spills(tmp_path)

    assert (tmp_path / link).is_symlink()
    assert notes.read_text() == "mine"


def test_the_spills_beside_a_link_are_removed(delivery: Delivery, tmp_path: Path) -> None:
    delivery.send(event("x" * BOUND))
    (tmp_path / ".outbox/7").mkdir()
    (tmp_path / ".outbox/7/frames").symlink_to(tmp_path)

    remove_left_spills(tmp_path)

    assert sorted((tmp_path / ".outbox").rglob("*")) == [
        tmp_path / ".outbox/1",
        tmp_path / ".outbox/7",
        tmp_path / ".outbox/7/frames",
    ]


def test_a_spilled_file_stands_until_its_frames_acknowledgement(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    event_file, call_file = tmp_path / ".outbox/1/frames/1", tmp_path / ".outbox/1/frames/2"
    sent = [delivery.send(event("x" * BOUND)), delivery.send(call("c-1", "y" * BOUND))]
    assert connection.frames() == sent
    assert json.loads(event_file.read_bytes()) == {"text": "x" * BOUND}

    delivery.acknowledge(AckFrame(seq=1))
    assert not event_file.exists()
    assert call_file.exists()

    delivery.acknowledge(CallResultFrame(call_id="c-1", ok=True, result="r"))
    assert not call_file.exists()


def test_a_spilled_file_is_removed_where_the_log_acknowledges_its_frame(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    delivery.send(event("x" * BOUND))

    delivery.attach(AttachFrame(acknowledged=f"{LIFE}/1", turn=None, asks=[], held=[]))

    assert not (tmp_path / ".outbox/1/frames/1").exists()


def test_a_spilled_file_the_session_removed_is_written_again_with_its_frame(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    sent = delivery.send(event("x" * BOUND))
    (tmp_path / ".outbox/1/frames/1").unlink()

    assert presented(delivery, tmp_path) == [sent]

    (tmp_path / ".outbox/1/frames/1").unlink()
    assert delivery.acknowledge(AckFrame(seq=1)) == Acknowledged(frame=sent, by=AckFrame(seq=1))


@pytest.mark.parametrize("connected", [True, False])
def test_a_frame_whose_spill_is_refused_raises_to_its_sender_and_is_never_presented(
    delivery: Delivery, tmp_path: Path, connected: bool
) -> None:
    if connected:
        delivery.present(HELLO, Connection(tmp_path).write)
    (tmp_path / ".outbox").write_text("in the way")

    with pytest.raises(SpillBlockedError, match=r"^" + re.escape(blocked(tmp_path / ".outbox")) + "$"):
        delivery.send(call("c-1", "y" * BOUND))
    assert (tmp_path / ".outbox").read_text() == "in the way"

    (tmp_path / ".outbox").unlink()
    assert presented(delivery, tmp_path) == []


def test_a_spill_the_disk_refuses_midway_leaves_no_file(
    delivery: Delivery, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = os.write

    def fill_the_disk(file: int, data: bytes) -> int:
        write(file, data[:10])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(os, "write", fill_the_disk)

    with pytest.raises(OSError, match="No space left on device"):
        delivery.send(call("c-1", "y" * BOUND))

    assert not (tmp_path / ".outbox/1/frames/1").exists()


def test_presenting_a_spilled_frame_writes_its_file_only_where_it_is_gone(delivery: Delivery, tmp_path: Path) -> None:
    sent = delivery.send(call("c-1", "y" * BOUND))
    file = tmp_path / ".outbox/1/frames/1"
    file.chmod(0o400)
    assert presented(delivery, tmp_path) == [sent]

    # Gone with its directory, and no place to write it again: whoever presents it meets the failure.
    shutil.rmtree(tmp_path / ".outbox")
    (tmp_path / ".outbox").write_text("in the way")
    with pytest.raises(SpillBlockedError):
        delivery.present(HELLO, Connection(tmp_path).write)

    (tmp_path / ".outbox").unlink()
    assert presented(delivery, tmp_path) == [sent]


def test_a_spilled_file_that_cannot_be_removed_raises(
    delivery: Delivery, connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery.send(event("x" * BOUND))

    refuse_to_remove(monkeypatch, "1")
    with pytest.raises(PermissionError):
        delivery.acknowledge(AckFrame(seq=1))


def test_a_file_in_place_of_a_spills_directory_is_the_workspaces_and_stays_at_the_acknowledgement(
    delivery: Delivery, connection: Connection, tmp_path: Path
) -> None:
    delivery.send(event("x" * BOUND))
    shutil.rmtree(tmp_path / ".outbox/1/frames")
    (tmp_path / ".outbox/1/frames").write_text("mine")

    delivery.acknowledge(AckFrame(seq=1))

    assert (tmp_path / ".outbox/1/frames").read_text() == "mine"


def test_a_directory_in_place_of_a_spill_raises_naming_it(delivery: Delivery, tmp_path: Path) -> None:
    (tmp_path / ".outbox/1/frames/1").mkdir(parents=True)

    with pytest.raises(SpillBlockedError, match=r"^" + re.escape(blocked(tmp_path / SPILLED_FILE)) + "$"):
        delivery.send(event("x" * BOUND))

    assert (tmp_path / ".outbox/1/frames/1").is_dir()


def test_a_workspace_that_is_not_there_takes_no_spill_and_has_none_to_sweep(tmp_path: Path) -> None:
    workspace = tmp_path / "gone"
    delivery = Delivery(engine_id=LIFE, max_body_bytes=BOUND, workspace=workspace)

    with pytest.raises(FileNotFoundError) as raised:
        delivery.send(event("x" * BOUND))

    assert raised.value.filename == str(workspace)
    remove_left_spills(workspace)


SPILLED_FILE = ".outbox/1/frames/1"
ON_THE_WAY = [".outbox", ".outbox/1", ".outbox/1/frames", SPILLED_FILE]


def link_in_the_way(workspace: Path, link: str) -> Path:
    """Put at ``link`` a link to a place of the person's, and return the file of the person's the spill would reach."""
    persons = workspace / "the persons"
    rest = Path(SPILLED_FILE).relative_to(link)
    target = persons / rest if rest != Path() else persons / "notes.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("mine")
    place = workspace / link
    if place.is_dir():
        shutil.rmtree(place)
    else:
        place.unlink(missing_ok=True)
    place.parent.mkdir(parents=True, exist_ok=True)
    place.symlink_to(persons if rest != Path() else target)
    return target


def blocked(entry: Path) -> str:
    return (
        f"{entry} is the workspace's own, a link or another file, and the engine spills nothing through it; "
        "removing it from the workspace lets the engine spill there again"
    )


@pytest.mark.parametrize("link", ON_THE_WAY)
def test_a_spill_writes_nothing_through_a_link_on_its_way(delivery: Delivery, tmp_path: Path, link: str) -> None:
    target = link_in_the_way(tmp_path, link)

    with pytest.raises(SpillBlockedError) as raised:
        delivery.send(event("x" * BOUND))

    assert str(raised.value) == blocked(tmp_path / link)
    assert target.read_text() == "mine"
    assert (tmp_path / link).is_symlink()


@pytest.mark.parametrize("link", ON_THE_WAY)
def test_an_acknowledgement_removes_nothing_a_link_leads_to(
    delivery: Delivery, connection: Connection, tmp_path: Path, link: str
) -> None:
    delivery.send(event("x" * BOUND))
    target = link_in_the_way(tmp_path, link)

    delivery.acknowledge(AckFrame(seq=1))

    assert target.read_text() == "mine"


def test_a_spilled_file_whose_place_a_link_took_is_never_written_through_when_presented(
    delivery: Delivery, tmp_path: Path
) -> None:
    delivery.send(event("x" * BOUND))
    target = link_in_the_way(tmp_path, ".outbox/1")

    with pytest.raises(SpillBlockedError):
        delivery.present(HELLO, Connection(tmp_path).write)

    assert target.read_text() == "mine"


def test_a_spill_writes_nothing_into_a_hard_link_in_its_place(delivery: Delivery, tmp_path: Path) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("mine")
    (tmp_path / ".outbox/1/frames").mkdir(parents=True)
    (tmp_path / SPILLED_FILE).hardlink_to(notes)

    with pytest.raises(SpillBlockedError, match=r"^" + re.escape(blocked(tmp_path / SPILLED_FILE)) + "$"):
        delivery.send(event("x" * BOUND))
    assert delivery.acknowledge(AckFrame(seq=1)) is None

    assert notes.read_text() == "mine"
    assert (tmp_path / SPILLED_FILE).read_text() == "mine"


@contextlib.contextmanager
def within_the_deadline() -> Iterator[None]:
    """Raise ``TimeoutError`` in the block where it has not returned within the deadline."""

    def hung(*_: object) -> NoReturn:
        raise TimeoutError

    before = signal.signal(signal.SIGALRM, hung)
    signal.setitimer(signal.ITIMER_REAL, DEADLINE_SECONDS)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def test_a_spill_refuses_a_fifo_in_its_place_at_once(delivery: Delivery, tmp_path: Path) -> None:
    (tmp_path / ".outbox/1/frames").mkdir(parents=True)
    os.mkfifo(tmp_path / SPILLED_FILE)

    with within_the_deadline(), pytest.raises(SpillBlockedError, match=re.escape(blocked(tmp_path / SPILLED_FILE))):
        delivery.send(event("x" * BOUND))

    assert stat.S_ISFIFO((tmp_path / SPILLED_FILE).lstat().st_mode)


def test_a_spilled_file_whose_place_a_fifo_took_is_refused_at_once_when_presented(
    delivery: Delivery, tmp_path: Path
) -> None:
    delivery.send(event("x" * BOUND))
    (tmp_path / SPILLED_FILE).unlink()
    os.mkfifo(tmp_path / SPILLED_FILE)

    with within_the_deadline(), pytest.raises(SpillBlockedError, match=re.escape(blocked(tmp_path / SPILLED_FILE))):
        delivery.present(HELLO, Connection(tmp_path).write)


# --- Down frames ----------------------------------------------------------------------------

REPLIED: list[tuple[KeptDownFrame, Any]] = [
    (turn_frame("d-1"), TakenFrame(id="d-1")),
    (InterruptFrame(id="d-1", turn=1), TakenFrame(id="d-1")),
    (AnswerFrame(id="d-1", ask_id="a-1", outcome="expired"), TakenFrame(id="d-1")),
    (RewindFrame(id="d-1", turn=1), RewindResultFrame(id="d-1", files_restored=True)),
    (ShutdownFrame(id="d-1"), ShutdownResultFrame(id="d-1", ok=True)),
]


@pytest.mark.parametrize(("frame", "reply"), REPLIED)
def test_a_down_frame_is_taken_once_and_answered_each_time_with_the_same_reply(
    delivery: Delivery, connection: Connection, tmp_path: Path, frame: KeptDownFrame, reply: Reply
) -> None:
    assert delivery.take(frame) is True
    assert connection.frames() == []
    delivery.reply(reply)
    assert connection.frames() == [reply]

    delivery.attach(NOTHING_LOGGED)
    delivery.present(HELLO, connection.write)
    assert connection.frames() == [HELLO]
    assert delivery.take(frame) is False
    assert connection.frames() == [reply]


def test_a_down_frame_sent_again_while_its_act_runs_is_answered_once_at_the_acts_end(
    delivery: Delivery, connection: Connection
) -> None:
    rewind = RewindFrame(id="d-1", turn=1)
    result = RewindResultFrame(id="d-1", files_restored=False)

    assert delivery.take(rewind) is True
    assert delivery.take(rewind) is False
    assert connection.frames() == []

    delivery.reply(result)
    assert connection.frames() == [result]


def test_a_reply_given_with_no_connection_waits_for_its_frame_to_be_sent_again(
    delivery: Delivery, tmp_path: Path
) -> None:
    interrupt = InterruptFrame(id="d-1", turn=1)
    delivery.take(interrupt)
    delivery.reply(TakenFrame(id="d-1"))

    connection = Connection(tmp_path)
    delivery.present(HELLO, connection.write)
    assert connection.frames() == [HELLO]
    assert delivery.take(interrupt) is False
    assert connection.frames() == [TakenFrame(id="d-1")]
