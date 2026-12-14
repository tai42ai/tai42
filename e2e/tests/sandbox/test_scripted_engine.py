"""The scripted engine: its start, its relay, its frames in flight and its end, over real processes."""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

import pytest

from tai42_e2e_fixtures.sandbox_runner import EXEC_ROUTES_SETTING, resolve_launch
from tai42_e2e_fixtures.scripted_engine.routes import exec_routes
from tai42_e2e_fixtures.scripted_engine.wire import codec, placed_values, protocol

from ._engine_home import EngineHome, start_frame, turn_frame

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

# One turn of one text.
_ANSWER = """
async def play(engine):
    turn = await engine.next_turn()
    engine.send_event(turn.turn, "message.final", {"text": turn.input.text})
    engine.send_figures(turn.turn, input_tokens=1, output_tokens=2, cost_usd=0.5)
    await engine.end_turn(turn.turn)
"""

# A start that waits, its lock held, until the test opens the gate.
_GATED = """
def gated(home):
    (home / "waiting").touch()
    with (home / "gate").open() as gate:
        gate.read()
CASE["before_listen"] = gated
"""


def _engine_id(hello: object) -> str:
    return getattr(hello, "engine_id", "")


# --- The start ------------------------------------------------------------------------------


async def test_a_start_leaves_a_daemon_that_answers_hello(home: EngineHome) -> None:
    relay = await home.started("")
    assert relay.hello is not None
    assert (relay.hello.sdk_version, relay.hello.state) == (protocol.CLAUDE_AGENT_SDK_VERSION, "idle")


async def test_a_start_on_a_daemon_already_up_changes_nothing(home: EngineHome) -> None:
    first = await home.started("")
    assert await home.start() == (0, "")
    assert _engine_id((await home.attach()).hello) == _engine_id(first.hello)
    assert len(home.daemons) == 1


async def test_a_second_start_joins_the_one_being_made(home: EngineHome) -> None:
    os.mkfifo(home.path / "gate")
    home.play(_GATED)
    starts = [await home.spawn("start") for _ in range(2)]
    for start in starts:
        assert start.stdin is not None
        start.stdin.write(codec.write_down_frame(start_frame()))
        start.stdin.close()
    await home.wait_until_there("waiting")
    assert [start.returncode for start in starts] == [None, None]
    home.open_gate()
    assert [await start.wait() for start in starts] == [0, 0]
    assert len(home.daemons) == 1


async def test_a_waiting_start_starts_the_daemon_where_the_first_one_died(home: EngineHome) -> None:
    os.mkfifo(home.path / "gate")
    home.play(
        _GATED
        + """
def dies_once(home):
    if not (home / "died").exists():
        gated(home)
        (home / "died").touch()
        os.kill(os.getpid(), signal.SIGKILL)
CASE["before_listen"] = dies_once
"""
    )
    first = await home.spawn("start")
    assert first.stdin is not None
    first.stdin.write(codec.write_down_frame(start_frame()))
    first.stdin.close()
    await home.wait_until_there("waiting")
    second = await home.spawn("start")
    assert second.stdin is not None
    second.stdin.write(codec.write_down_frame(start_frame()))
    second.stdin.close()
    home.open_gate()
    assert await second.wait() == 0
    assert await first.wait() == 1
    assert first.stderr is not None
    assert await first.stderr.read() == b"the engine's daemon ended before it listened\n"
    assert len(home.daemons) == 2
    await home.attach()


async def test_a_start_step_that_raises_is_the_starts_failure(home: EngineHome) -> None:
    home.play("""
def refuse(home):
    raise OSError("no room")
CASE["before_listen"] = refuse
""")
    assert await home.start() == (1, "OSError: no room\n")
    assert home.is_free()


async def test_an_engine_lives_on_a_home_deeper_than_a_sockets_path_may_be(home: EngineHome) -> None:
    assert len(os.fsencode(home.path / "engine.sock")) > 107
    assert await home.start() == (0, "")
    assert (home.path / "engine.sock").is_socket()
    relay = await home.attach()
    # A second start asks the daemon over the same socket.
    assert await home.start() == (0, "")
    assert await relay.ended() == (0, "")
    assert len(home.daemons) == 1


async def test_a_start_after_a_killed_daemon_is_a_new_life(home: EngineHome) -> None:
    first = await home.started("")
    os.kill(home.daemons[0], signal.SIGKILL)
    assert await first.ended() == (0, "")
    await home.wait_until_free()
    assert (home.path / "engine.sock").exists()
    assert await home.start() == (0, "")
    assert _engine_id((await home.attach()).hello) != _engine_id(first.hello)


async def test_a_start_that_reads_no_start_frame_fails(home: EngineHome) -> None:
    code, stderr = await home.run("start", codec.write_down_frame(protocol.ShutdownFrame(id="s")))
    assert code == 1
    assert "a start reads a start frame, not ShutdownFrame(id='s')" in stderr


async def test_the_case_sets_the_sdk_version_and_reads_the_start_frame(home: EngineHome) -> None:
    relay = await home.started("""
CASE["sdk_version"] = "0.0.1"
async def play(engine):
    await engine.fail("code", f"{engine.start.options} {engine.engine_id}")
""")
    assert relay.hello is not None
    assert relay.hello.sdk_version == "0.0.1"
    failed = await relay.read_a(protocol.FailFrame)
    assert (failed.code, failed.message) == ("code", f"{{'model': 'acme'}} {relay.hello.engine_id}")


async def test_the_engine_runs_where_the_kinds_package_cannot_be_imported(home: EngineHome) -> None:
    # As every test of this file: the daemon's process refuses the kind's package, and the relay's too.
    relay = await home.started("""
async def play(engine):
    try:
        import tai42_agents.claude_code
    except ImportError as refusal:
        await engine.fail("refused", str(refusal))
""")
    assert (await relay.read_a(protocol.FailFrame)).message == "the kind's package is imported"


# --- A turn and its acts --------------------------------------------------------------------


async def test_a_turn_runs_to_its_last_frame(home: EngineHome) -> None:
    relay = await home.started(_ANSWER)
    await relay.send(turn_frame(7))
    assert await relay.read() == protocol.TakenFrame(id="turn-7")
    event = await relay.read_a(protocol.EventFrame)
    assert (event.seq, event.turn, event.event.name, event.event.data) == (1, 7, "message.final", {"text": "hello"})
    assert await relay.read() == protocol.FiguresFrame(seq=2, turn=7, input_tokens=1, output_tokens=2, cost_usd=0.5)
    assert await relay.read() == protocol.TurnDoneFrame(seq=3, turn=7)

    during = (await home.attach()).hello
    assert during is not None
    assert (during.state, during.turn) == ("mid_turn", 7)


async def test_the_engine_asks_calls_and_describes_and_reads_each_answer(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    turn = (await engine.next_turn()).turn
    definition = await engine.describe("echo")
    result = await engine.call(turn, "echo", {"say": "hi"}, work_id="w")
    raised = await engine.ask(turn, "Go on?", answer_format="choice", options=["yes", "no"])
    answer = await engine.answer(raised.ask_id)
    refused = await engine.ask(turn, "Again?", answer_format="text")
    engine.send_event(turn, "message.final", {"read": [
        definition.definition, result.result, answer.outcome, answer.answer, refused.error]})
""")
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    assert await relay.read() == protocol.DescribeFrame(seq=1, name="echo")
    await relay.send(protocol.DescribeResultFrame(name="echo", definition={"type": "object"}))
    call = await relay.read_a(protocol.CallFrame)
    assert (call.seq, call.turn, call.work_id, call.name, call.arguments) == (2, 1, "w", "echo", {"say": "hi"})
    await relay.send(protocol.CallResultFrame(call_id=call.call_id, ok=True, result="hi"))
    asked = protocol.AskFrame(seq=3, turn=1, question="Go on?", answer_format="choice", options=["yes", "no"])
    assert await relay.read() == asked
    await relay.send(protocol.AskRaisedFrame(seq=3, ask_id="ask-1"))
    await relay.send(protocol.AnswerFrame(id="a", ask_id="ask-1", outcome="answered", answer="yes"))
    assert await relay.read() == protocol.TakenFrame(id="a")
    await relay.read_a(protocol.AskFrame)
    # A next holder hands the same answer again, under an id of its own.
    await relay.send(protocol.AnswerFrame(id="b", ask_id="ask-1", outcome="withdrawn", cause="late"))
    assert await relay.read() == protocol.TakenFrame(id="b")
    await relay.send(protocol.AskRaisedFrame(seq=4, error="work w is not open"))
    final = await relay.read_a(protocol.EventFrame)
    assert final.event.data == {"read": [{"type": "object"}, "hi", "answered", "yes", "work w is not open"]}


async def test_an_interrupt_reaches_the_script_of_its_turn(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    turn = (await engine.next_turn()).turn
    await engine.interrupted(turn)
    await engine.end_turn(turn)
""")
    stops = [protocol.InterruptFrame(id="other", turn=9), protocol.InterruptFrame(id="stop", turn=1)]
    await relay.send(turn_frame(1), *stops)
    assert [await relay.read_a(protocol.TakenFrame) for _ in range(3)] == [
        protocol.TakenFrame(id="turn-1"),
        protocol.TakenFrame(id="other"),
        protocol.TakenFrame(id="stop"),
    ]
    assert await relay.read() == protocol.TurnDoneFrame(seq=1, turn=1)


async def test_the_engine_opens_a_turn_of_its_own(home: EngineHome) -> None:
    case = """
async def play(engine):
    opened = await engine.open_turn("task-notification")
    await engine.end_turn(opened.turn, origin_kind="task-notification")
"""
    relay = await home.started(case)
    assert await relay.read() == protocol.EngineTurnFrame(seq=1, kind="task-notification")
    await relay.send(protocol.TurnOpenedFrame(seq=1, turn=4))
    assert await relay.read() == protocol.TurnDoneFrame(seq=2, turn=4, origin_kind="task-notification")


async def test_a_turn_that_crosses_the_engines_own_is_the_next_turn(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    opened = await engine.open_turn(None)
    turn = await engine.next_turn()
    engine.send_event(turn.turn, "message.final", {"opened": opened})
""")
    assert await relay.read() == protocol.EngineTurnFrame(seq=1, kind=None)
    await relay.send(turn_frame(2))
    await relay.read_a(protocol.TakenFrame)
    assert (await relay.read_a(protocol.EventFrame)).event.data == {"opened": None}
    # Its answer, sent before the holder saw the crossing, changes nothing.
    await relay.send(protocol.TurnOpenedFrame(seq=1, turn=3))
    hello = (await home.attach()).hello
    assert hello is not None
    assert hello.turn == 2


async def test_the_script_reads_the_credentials_the_holder_placed(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    placed = await engine.next_credentials()
    await engine.fail("placed", f"{placed.signin.way} {placed.secret} {placed.options}")
""")
    signin = protocol.ConnectionSignin(way="key", label="Key")
    await relay.send(protocol.CredentialsFrame(id="c", signin=signin, secret=["ACME_KEY"], options={"model": "other"}))
    assert await relay.read() == protocol.TakenFrame(id="c")
    assert (await relay.read_a(protocol.FailFrame)).message == "key ['ACME_KEY'] {'model': 'other'}"


async def test_a_rewind_is_answered_by_the_script_and_once(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    rewind = await engine.next_rewind()
    (engine.home / "last-rewind").write_text(str(rewind.turn))
    engine.finish_rewind(rewind, files_restored=True)
    engine.refuse_rewind(await engine.next_rewind(), "no such turn")
""")
    done = protocol.RewindResultFrame(id="one", files_restored=True)
    await relay.send(protocol.RewindFrame(id="one", turn=3))
    assert await relay.read() == done
    assert (home.path / "last-rewind").read_text() == "3"
    await relay.send(protocol.RewindFrame(id="one", turn=3), protocol.RewindFrame(id="two", turn=2))
    assert await relay.read() == done
    refused = protocol.FrameError(code="rewind_refused", message="no such turn")
    assert await relay.read() == protocol.RewindResultFrame(id="two", error=refused)


def test_only_the_daemons_two_commands_are_routed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    routes = exec_routes(tmp_path / "case.py")
    monkeypatch.setenv(EXEC_ROUTES_SETTING, json.dumps(routes))
    program = ["python3", "-m", "engine.tai_engine"]
    assert resolve_launch([*program, "start"]) == [sys.executable, str(tmp_path / "case.py")]
    assert Path(resolve_launch([*program, "attach"])[1]).is_file()
    for command in ("settle", "fork", "fork-read", "rewind-state"):
        assert resolve_launch([*program, command]) == [sys.executable, "-m", "engine.tai_engine", command]


async def test_a_conversations_id_is_stored_only_after_a_turn_was_taken(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    try:
        engine.store_conversation("early")
    except RuntimeError as refusal:
        engine.send_event(0, "refused", {"text": str(refusal)})
    turn = (await engine.next_turn()).turn
    engine.store_conversation("one")
    engine.send_event(turn, "stored", {})
    await engine.next_turn()
    engine.forget_conversation()
    engine.send_event(turn, "forgotten", {})
""")
    stored = home.path / "sdk-session-id"
    refused = await relay.read_a(protocol.EventFrame)
    assert refused.event.data == {"text": "an engine that took no turn knows no conversation's id"}
    assert not stored.exists()
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    await relay.read_a(protocol.EventFrame)
    assert stored.read_text() == "one"
    await relay.send(turn_frame(2))
    await relay.read_a(protocol.TakenFrame)
    await relay.read_a(protocol.EventFrame)
    assert not stored.exists()


# --- The frames in flight -------------------------------------------------------------------


async def test_what_no_one_answered_is_presented_on_the_next_relay(home: EngineHome) -> None:
    relay = await home.started(_ANSWER)
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    sent = [await relay.read() for _ in range(3)]
    await relay.ack(1)

    # The join ends the relay before it.
    following = await home.attach()
    assert await relay.ended() == (0, "")
    assert [await following.read() for _ in range(2)] == sent[1:]
    # The turn's last frame takes its figures with it.
    await following.ack(3)
    await following.send(protocol.ShutdownFrame(id="s"))
    assert await following.read() == protocol.ShutdownResultFrame(id="s", ok=True)


async def test_the_log_answers_what_it_holds_of_this_life(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    turn = (await engine.next_turn()).turn
    engine.send_event(turn, "one", {})
    asking = asyncio.create_task(engine.ask(turn, "Go on?", answer_format="text"))
    await asyncio.sleep(0)
    engine.send_event(turn, "two", {})
    engine.send_figures(turn, input_tokens=None, output_tokens=None, cost_usd=None)
    engine.send_event(turn, "three", {})
    engine.send_event(turn, "raised", {"ask_id": (await asking).ask_id})
""")
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    sent = [await relay.read() for _ in range(5)]
    engine_id = _engine_id(relay.hello)

    # Another life's id answers nothing.
    elsewhere = await home.attach(acknowledged=codec.frame_id("another", 5))
    assert [await elsewhere.read() for _ in range(5)] == sent

    # The second event is on the log, the question is raised; the figures are not on it by their own ``seq``.
    asks = [protocol.RaisedAsk(frame_id=codec.frame_id(engine_id, 2), ask_id="ask-1")]
    following = await home.attach(acknowledged=codec.frame_id(engine_id, 4), asks=asks)
    assert [await following.read() for _ in range(2)] == sent[3:]
    assert (await following.read_a(protocol.EventFrame)).event.data == {"ask_id": "ask-1"}


async def test_a_usage_on_the_log_answers_the_turns_end_and_its_figures(home: EngineHome) -> None:
    relay = await home.started(_ANSWER)
    await relay.send(turn_frame(1))
    for _ in range(4):
        await relay.read()
    following = await home.attach(acknowledged=codec.frame_id(_engine_id(relay.hello), 3))
    # ``hello`` follows the log's answer: the turn is over.
    assert following.hello is not None
    assert following.hello.state == "idle"
    await following.send(protocol.ShutdownFrame(id="s"))
    assert await following.read() == protocol.ShutdownResultFrame(id="s", ok=True)


async def test_a_turn_the_log_holds_open_answers_the_engines_request(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    opened = await engine.open_turn("task-notification")
    engine.send_event(opened.turn, "message.final", {})
""")
    await relay.read_a(protocol.EngineTurnFrame)
    opened = protocol.OpenTurn(turn=6, frame_id=codec.frame_id(_engine_id(relay.hello), 1))
    following = await home.attach(turn=opened)
    assert following.hello is not None
    assert (following.hello.state, following.hello.turn) == ("mid_turn", 6)
    assert (await following.read_a(protocol.EventFrame)).turn == 6


async def test_a_frame_sent_again_is_taken_once(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    while True:
        turn = await engine.next_turn()
        engine.send_event(turn.turn, "message.final", {})
""")
    await relay.send(turn_frame(1), turn_frame(1), turn_frame(2))
    read = [await relay.read() for _ in range(5)]
    assert [frame for frame in read if isinstance(frame, protocol.TakenFrame)] == [
        protocol.TakenFrame(id="turn-1"),
        protocol.TakenFrame(id="turn-1"),
        protocol.TakenFrame(id="turn-2"),
    ]
    assert [frame.turn for frame in read if isinstance(frame, protocol.EventFrame)] == [1, 2]


async def test_a_frame_lost_with_its_relay_is_taken_from_the_next(home: EngineHome) -> None:
    relay = await home.started(
        """
async def play(engine):
    engine.lose_next(protocol.TurnFrame)
    turn = await engine.next_turn()
    engine.send_event(turn.turn, "message.final", {})
"""
    )
    await relay.send(turn_frame(1))
    assert await relay.ended() == (0, "")
    following = await home.attach()
    assert following.hello is not None
    assert following.hello.state == "idle"
    await following.send(turn_frame(1))
    assert await following.read() == protocol.TakenFrame(id="turn-1")
    assert (await following.read_a(protocol.EventFrame)).seq == 1


async def test_the_script_ends_a_connection_and_lives_on(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    await engine.next_turn()
    engine.end_connection()
    engine.send_event(1, "message.final", {})
""")
    await relay.send(turn_frame(1))
    assert await relay.read() == protocol.TakenFrame(id="turn-1")
    assert await relay.ended() == (0, "")
    await (await home.attach()).read_a(protocol.EventFrame)


async def test_a_killed_relay_loses_nothing(home: EngineHome) -> None:
    relay = await home.started(_ANSWER)
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    event = await relay.read_a(protocol.EventFrame)
    relay.process.kill()
    await relay.process.wait()
    assert await (await home.attach()).read() == event


async def test_a_payload_over_the_bound_is_a_file_until_its_frame_is_answered(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    turn = (await engine.next_turn()).turn
    engine.send_event(turn, "message.final", {"text": "x" * 5000})
    await engine.end_turn(turn)
""")
    await relay.send(turn_frame(3))
    await relay.read_a(protocol.TakenFrame)
    spilled = home.workspace / ".outbox" / "3" / "frames" / "1"
    assert (await relay.read_a(protocol.EventFrame)).event.data == {"text": "x" * 5000}
    assert spilled.exists()
    await relay.read_a(protocol.TurnDoneFrame)
    await relay.ack(1, 2)
    await relay.send(protocol.ShutdownFrame(id="s"))
    await relay.read_a(protocol.ShutdownResultFrame)
    assert not spilled.exists()


# --- The relay ------------------------------------------------------------------------------


async def test_a_relay_ends_before_the_frame_that_would_pass_its_output(home: EngineHome) -> None:
    case = """
async def play(engine):
    turn = (await engine.next_turn()).turn
    for word in ("one", "two"):
        engine.send_event(turn, "message.delta", {"text": word * 200})
"""
    await home.started(case)
    relay = await home.attach(output_max_bytes=1200)
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    await relay.read_a(protocol.EventFrame)
    assert await relay.read() == protocol.RelayEndFrame()
    assert await relay.ended() == (0, "")
    following = await home.attach(acknowledged=codec.frame_id(_engine_id(relay.hello), 1))
    assert (await following.read_a(protocol.EventFrame)).event.data == {"text": "two" * 200}


async def test_a_relays_whole_output_is_within_its_bound(home: EngineHome) -> None:
    await home.started(_ANSWER)
    relay = await home.relay(output_max_bytes=400)
    await relay.send(protocol.AttachFrame(acknowledged=None, turn=None, asks=[]), turn_frame(1))
    written = await relay.stdout.read()
    assert len(written) <= 400
    assert written.endswith(b'"type":"relay_end"}')


async def test_a_join_no_daemon_answers_is_refused(home: EngineHome) -> None:
    relay = await home.relay()
    code, stderr = await relay.ended()
    assert code == 1
    assert stderr.startswith("no engine answers: FileNotFoundError: ")


async def test_a_join_to_a_dead_daemons_socket_is_refused(home: EngineHome) -> None:
    await home.started("")
    os.kill(home.daemons[0], signal.SIGKILL)
    await home.wait_until_free()
    code, stderr = await (await home.relay()).ended()
    assert code == 1
    assert stderr.startswith("no engine answers: ConnectionRefusedError: ")


@pytest.mark.parametrize(
    ("written", "fault"),
    [
        (rb'b"9\n{\"v\":1234}"[:-1]', "a frame's body is not JSON"),
        (rb'b"7\n{\"v\":1}"', "a frame of version 1, not 2: "),
        (rb'b"seven\n"', "a malformed length line: seven"),
    ],
)
async def test_bytes_that_are_no_frame_reach_the_holder(home: EngineHome, written: bytes, fault: str) -> None:
    relay = await home.started(f"""
async def play(engine):
    await engine.next_turn()
    engine.write_raw({written.decode()})
""")
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    with pytest.raises(codec.ProtocolFault) as raised:
        await relay.read()
    assert str(raised.value).startswith(fault)


async def test_raw_bytes_need_a_relay(home: EngineHome) -> None:
    home.play("""
async def play(engine):
    try:
        engine.write_raw(b"x")
    except RuntimeError as refusal:
        await engine.fail("refused", str(refusal))
""")
    assert await home.start() == (0, "")
    assert (await (await home.attach()).read_a(protocol.FailFrame)).message == "no relay is joined to write to"


# --- The life's end -------------------------------------------------------------------------


async def test_a_script_that_raises_ends_the_engine_with_its_text(home: EngineHome) -> None:
    relay = await home.started("""
async def play(engine):
    await engine.next_turn()
    raise LookupError("no such row")
""")
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    assert await relay.read() == protocol.FatalFrame(message="LookupError: no such row")
    assert await relay.ended() == (0, "")
    await home.wait_until_free()


@pytest.mark.parametrize(
    ("sent", "text"),
    [
        (b'8\n{"v": 1}', 'a frame of version 1, not 2: {"v": 1}'),
        (
            codec.write_down_frame(protocol.AskRaisedFrame(seq=1, ask_id="a")),
            "ValueError: ask_raised does not answer frame 1, a EventFrame",
        ),
        (
            codec.write_down_frame(protocol.TurnOpenedFrame(seq=2, turn=1)),
            "ValueError: turn_opened answers frame 2, which was never sent",
        ),
        (
            codec.write_down_frame(start_frame()),
            "NotImplementedError: a scripted engine plays no start frame on a connection",
        ),
    ],
)
async def test_what_the_holder_may_not_send_ends_the_engine(home: EngineHome, sent: bytes, text: str) -> None:
    relay = await home.started("""
async def play(engine):
    engine.send_event(0, "message.final", {})
""")
    await relay.read_a(protocol.EventFrame)
    relay.stdin.write(sent)
    assert await relay.read() == protocol.FatalFrame(message=text)


async def test_a_relay_that_does_not_attach_first_ends_the_engine(home: EngineHome) -> None:
    await home.started("")
    relay = await home.relay()
    await relay.send(turn_frame(1))
    assert await relay.read() == protocol.FatalFrame(message="TypeError: a relay's first frame is attach, not turn")


async def test_a_shutdown_ends_the_open_turn_and_waits_for_every_answer(home: EngineHome) -> None:
    (home.path / "creds" / "files").mkdir(parents=True)
    (home.path / "creds" / "files" / "ACME_KEY").write_text("value")
    (home.path / placed_values.PLACED_VALUES_FILE).write_text("value\n")
    relay = await home.started("""
CASE["rewrite_transcript"] = lambda home: (home / "rewritten").touch()
async def play(engine):
    turn = (await engine.next_turn()).turn
    engine.send_event(turn, "message.delta", {})
    await engine.open_turn(None)
""")
    # The start paid what a dead life owed; the values this life placed are owed again.
    assert (home.path / "rewritten").exists()
    assert not (home.path / placed_values.PLACED_VALUES_FILE).exists()
    (home.path / "rewritten").unlink()
    (home.path / placed_values.PLACED_VALUES_FILE).write_text("value\n")
    await relay.send(turn_frame(1))
    await relay.read_a(protocol.TakenFrame)
    await relay.read_a(protocol.EventFrame)
    await relay.read_a(protocol.EngineTurnFrame)
    await relay.send(protocol.ShutdownFrame(id="lost"))
    assert await relay.read() == protocol.TurnDoneFrame(seq=3, turn=1)

    # A holder lost before the result: the next one's shutdown is answered at the same end.
    following = await home.attach()
    assert await following.read_a(protocol.EventFrame)
    assert await following.read_a(protocol.TurnDoneFrame)
    await following.send(protocol.ShutdownFrame(id="s"))
    await following.ack(1, 3)
    assert await following.read() == protocol.ShutdownResultFrame(id="lost", ok=True)
    assert await following.read() == protocol.ShutdownResultFrame(id="s", ok=True)
    assert await following.ended() == (0, "")
    await home.wait_until_free()
    assert (home.path / "rewritten").exists()
    assert not (home.path / "creds").exists()
    assert not (home.path / placed_values.PLACED_VALUES_FILE).exists()
    assert not (home.path / "engine.sock").exists()


_REWRITE_FAILS = """
CASE["rewrite_transcript"] = lambda home: "OSError: full at /store/one"
"""


async def test_a_shutdown_names_each_owed_step_that_failed(home: EngineHome) -> None:
    relay = await home.started(_REWRITE_FAILS)
    (home.path / placed_values.PLACED_VALUES_FILE).write_text("value\n")
    (home.path / "creds").write_text("no directory")
    await relay.send(protocol.ShutdownFrame(id="s"))
    result = await relay.read_a(protocol.ShutdownResultFrame)
    assert result.errors == [
        protocol.FrameError(code="transcript_redaction_failed", message="OSError: full at /store/one"),
        protocol.FrameError(
            code="credential_removal_failed",
            message="NotADirectoryError: [Errno 20] Not a directory: PosixPath('creds') at creds",
        ),
    ]
    assert (home.path / placed_values.PLACED_VALUES_FILE).exists()


async def test_a_start_that_cannot_redact_is_refused(home: EngineHome) -> None:
    (home.path / placed_values.PLACED_VALUES_FILE).write_text("value\n")
    home.play(_REWRITE_FAILS)
    assert await home.start() == (
        1,
        "the engine cannot start until the kept transcript is redacted: OSError: full at /store/one;"
        " closing the session removes its disks\n",
    )
    assert (home.path / placed_values.PLACED_VALUES_FILE).exists()
