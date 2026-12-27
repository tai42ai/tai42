"""The engine's conversation in a whole life: what a connect goes on from, the rewind, the redaction."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from tai42_agents.claude_code.engine.protocol import (
    AskFrame,
    CallFrame,
    ConnectionSignin,
    CredentialsFrame,
    DescribeFrame,
    EngineTurnFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    FrameError,
    InterruptFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
)
from tai42_agents.claude_code.engine.rewind_record import RecordedRewind, RewindRecord

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_sdk_fake import Connected, Requested, ScriptedClaude
from ._claude_transcript_fake import ScriptedTranscript
from ._claude_turn_engine import turn_frame
from ._engine_conversation import SECRET, Session, lines, owe_what_cannot_be_redacted
from ._engine_home import start_frame
from ._engine_life import CANCELLED, Holder, Life, an_attached_life, credentials, end_of, sent
from ._engine_tools import a_turn_with_a_tool, call_result, listed, tool_text
from ._session_home import enter_session_home
from ._waits import DEADLINE_SECONDS, let_run, until

NO_CONVERSATION = "No conversation found with session ID: an-id"
CHECKPOINTS = start_frame(enable_file_checkpointing=True)
REDACTING = replace(start_frame(), scrub_transcript=True)
ENGINE_IN_TURN = FrameError(
    code="rewind_refused", message="the engine is running a turn of its own: rewind once it ends"
)


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_session_home(tmp_path, monkeypatch)
    return tmp_path


def resumed(options: ClaudeAgentOptions) -> tuple[str | None, str | None]:
    return options.resume, options.resume_session_at


async def run_turn(life: Life, holder: Holder, number: int) -> None:
    holder.send(turn_frame(number))
    uuid = await life.next_message()
    life.claude.play(frames.init(), frames.result(uuid))
    await until(lambda: any(isinstance(frame, TurnDoneFrame) and frame.turn == number for frame in holder.read))


async def result_of(holder: Holder, id_: str) -> RewindResultFrame:
    def results() -> list[RewindResultFrame]:
        return [frame for frame in sent(holder, RewindResultFrame) if frame.id == id_]

    await holder.until(results)
    return results()[0]


# --- What a connect goes on from ------------------------------------------------------------


@asynchronous
async def test_a_conversation_is_resumed_by_the_next_life_at_the_cost_it_had() -> None:
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 1)
        stored = life.claude.session_id
        assert lines("sdk-session-id") == [stored]

    ScriptedTranscript(Path.cwd(), stored).unlinked({"type": "cost-state", "totalCostUSD": 1.5})
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-2"), turn_frame(2))
        assert resumed((await life.claude.next(Connected)).options) == (stored, None)
        life.claude.play(frames.result(await life.next_message(), total_cost_usd=1.75))
        assert (await holder.next(FiguresFrame)).cost_usd == 0.25


@asynchronous
async def test_a_cleared_conversation_is_resumed_under_its_new_id() -> None:
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1", model="one"))
        await run_turn(life, holder, 1)
        life.claude.play(
            frames.conversation_reset("the-new-id"),
            {**frames.init(), "session_id": "the-new-id"},
            frames.state_changed("idle"),
        )
        await until(lambda: Path("sdk-session-id").exists() and lines("sdk-session-id") == ["the-new-id"])
        assert lines("turns") == []
        holder.send(credentials("c-2", model="two"))
        await life.claude.next(Connected)
        assert resumed((await life.claude.next(Connected)).options) == ("the-new-id", None)


@asynchronous
async def test_a_resume_refused_in_a_turn_is_its_error_and_the_turn_runs_in_a_new_conversation() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        life.claude.refuse_connect(NO_CONVERSATION)
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        assert [options.resume for options in (client.options for client in life.clients)][1:] == [None]
        (error, _) = holder.events()
        assert error[:2] == (3, "error")
        assert NO_CONVERSATION in error[2]
        assert lines("sdk-session-id") == [life.claude.session_id]
        assert [line.split(" ")[0] for line in lines("turns")] == ["3"]


@asynchronous
async def test_a_resume_refused_between_turns_fails_the_session_and_keeps_the_conversation() -> None:
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1", model="one"))
        await run_turn(life, holder, 1)
        stored = lines("sdk-session-id")
        life.claude.refuse_connect(NO_CONVERSATION)
        holder.send(credentials("c-2", model="two"))
        failed = await holder.next(FailFrame)
        assert failed.code == "resume_failed"
        assert NO_CONVERSATION in failed.message
        assert lines("sdk-session-id") == stored
        assert not life.running.done()

        await run_turn(life, holder, 2)
        assert resumed(life.clients[-1].options) == (stored[0], None)


# --- The rewind -----------------------------------------------------------------------------


@asynchronous
async def test_a_rewind_restores_the_files_and_cuts_the_conversation_and_the_next_turn_resumes_it_plainly() -> None:
    session = Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        life.claude.answer("rewind_files", {})
        holder.send(credentials("c-1", model="one", enable_file_checkpointing=True))
        await run_turn(life, holder, 3)
        assert life.disconnects() == 0

        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=True)

        assert life.claude.requests == [{"subtype": "rewind_files", "user_message_id": session.second}]
        assert life.disconnects() == 2
        act = life.clients[1].options
        assert (act.resume, act.model, act.enable_file_checkpointing) == (session.id, "one", True)
        assert lines("turns") == [f"1 {session.first}"]
        record = json.loads(session.script.path.read_text(encoding="utf-8").splitlines()[-1])
        assert (record["leafUuid"], record["cutUuid"]) == (session.first_end, session.second)
        assert "r-1" not in holder.taken_ids()

        holder.send(turn_frame(4))
        await life.next_message()
        assert resumed(life.clients[2].options) == (session.id, None)


@asynchronous
async def test_a_rewind_before_any_credentials_runs_on_the_options_of_the_start() -> None:
    session = Session(Path.cwd())
    Path("creds").mkdir()
    Path("creds/A_TOKEN").write_text("left by an ended life")
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        life.claude.answer("rewind_files", {})
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=True)
        (client,) = life.clients
        assert (client.options.resume, client.options.enable_file_checkpointing) == (session.id, True)
        assert "A_TOKEN" not in client.options.env


@asynchronous
async def test_a_rewind_without_checkpoints_starts_no_claude_code() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=False)
        assert life.claude.acts == []


@asynchronous
async def test_a_rewind_refused_is_answered_with_its_text_and_the_engine_lives_on() -> None:
    async with an_attached_life() as (life, holder):
        holder.send(RewindFrame(id="r-1", turn=2))
        error = FrameError(
            code="rewind_refused",
            message="turn 2 has no point in the engine's conversation: the conversation was cleared since, or "
            "Claude Code showed the kind no message of it; name another turn",
        )
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=error)
        assert not life.running.done()


@asynchronous
async def test_a_rewind_while_claude_code_runs_is_refused() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        life.claude.play(frames.state_changed("running"))
        await until(lambda: not life.engine._drive.is_idle)
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=ENGINE_IN_TURN)
        assert life.disconnects() == 0


@asynchronous
async def test_a_rewind_after_claude_code_began_a_turn_of_its_own_not_yet_read_is_refused() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        drive = life.engine._drive
        unread = drive._unread
        assert unread is not None
        busy = drive._one_at_a_time
        # The drive is busy, as while a frame's write waits: what Claude Code sends meanwhile stays unread.
        await busy.acquire()
        life.claude.play(frames.state_changed("running"), frames.echo("own-1", "a prompt of its own"))
        # Both are received: the reader waits for the drive with the first, and the second is queued behind it.
        await until(lambda: bool(busy._waiters) and unread.qsize() == 1)
        holder.send(RewindFrame(id="r-1", turn=2))
        # The rewind's wait for what was received to be read is queued behind them while the drive is still busy.
        await until(lambda: unread.qsize() == 2)
        busy.release()
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=ENGINE_IN_TURN)
        await holder.next(EngineTurnFrame)
        assert life.disconnects() == 0
        assert not Path("last-rewind").exists()


@asynchronous
async def test_a_rewind_behind_one_that_ended_a_running_claude_code_is_made(monkeypatch: pytest.MonkeyPatch) -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        begin = RewindRecord.begin

        def begin_as_claude_code_runs(record: RewindRecord, turn: int, *, files_restored: bool) -> RecordedRewind:
            # The word read between the rewind's check and its disconnect.
            life.engine._drive._is_idle = False
            return begin(record, turn, files_restored=files_restored)

        monkeypatch.setattr(RewindRecord, "begin", begin_as_claude_code_runs)
        for id_, turn in (("r-1", 2), ("r-2", 1)):
            holder.send(RewindFrame(id=id_, turn=turn))
            assert await result_of(holder, id_) == RewindResultFrame(id=id_, files_restored=False)


@asynchronous
async def test_a_rewind_while_a_turn_of_the_engines_own_waits_for_its_number_is_refused() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        life.claude.play(frames.text_delta("a"), frames.result())
        await holder.next(EngineTurnFrame)
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=ENGINE_IN_TURN)
        assert life.disconnects() == 0


async def a_held_restore(life: Life, holder: Holder) -> None:
    """Have the rewind ``r-1`` wait for Claude Code to restore the files."""
    life.claude.hold("rewind_files")
    holder.send(RewindFrame(id="r-1", turn=2))
    await life.claude.next(Requested)


@asynchronous
async def test_a_rewind_asked_again_by_another_holder_waits_for_the_one_that_runs() -> None:
    Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        await a_held_restore(life, holder)
        holder.send(RewindFrame(id="r-2", turn=2), credentials("c-1"))
        await holder.taken("c-1")
        assert not any(isinstance(frame, RewindResultFrame) for frame in holder.read)
        life.claude.answer("rewind_files", {})
        for id_ in ("r-1", "r-2"):
            assert await result_of(holder, id_) == RewindResultFrame(id=id_, files_restored=True)
        assert len(life.claude.requests) == 1


@asynchronous
async def test_a_restore_claude_code_never_answers_is_the_engines_end_and_stays_pending() -> None:
    Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        life.claude.never_answer("rewind_files")
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await holder.to_the_end() == FatalFrame(
            message="RequestUnansweredError: Control request timeout: rewind_files"
        )
        assert lines("last-rewind") == ["2 true 2"]
        assert life.disconnects() == 1


@asynchronous
async def test_a_shutdown_ends_the_rewind_that_runs_and_its_claude_code() -> None:
    session = Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        await a_held_restore(life, holder)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert not any(isinstance(frame, RewindResultFrame) for frame in holder.read)
        assert life.disconnects() == 1
        assert lines("last-rewind") == ["2 true 2"]
        assert lines("turns") == [f"1 {session.first}", f"2 {session.second}"]
        await life.running


# --- The conversation's acts beside the engine's other acts -----------------------------------


@asynchronous
async def test_a_rewind_ends_the_interrupt_claude_code_had_not_answered() -> None:
    session = Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(credentials("c-1"), turn_frame(3))
        uuid = await life.next_message()
        holder.send(InterruptFrame(id="stop", turn=3))
        await life.requested()
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame)
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=False)
        # The SDK's own limit on the answer to a request.
        let_pass(60)
        await life.acted()
        await run_turn(life, holder, 4)
        assert resumed(life.clients[1].options) == (session.id, None)


class _RefusedLater:
    """A client whose resume Claude Code refuses once the test lets it."""

    def __init__(self, client: ClaudeSDKClient) -> None:
        self._client = client
        self.is_starting = asyncio.Event()
        self.may_refuse = asyncio.Event()

    async def connect(self) -> None:
        self.is_starting.set()
        await self.may_refuse.wait()
        await self._client.connect()


@asynchronous
async def test_a_resume_refused_at_a_restart_is_the_error_of_the_turn_that_waits_for_it() -> None:
    refused: list[_RefusedLater] = []

    def make_client(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
        client = claude.client(options)
        if options.model != "two" or refused:
            return client
        refused.append(_RefusedLater(client))
        return refused[0]

    async with an_attached_life(make_client) as (life, holder):
        holder.send(credentials("c-1", model="one"))
        await run_turn(life, holder, 1)
        stored = life.claude.session_id
        holder.send(credentials("c-2", model="two"))
        await until(lambda: refused)
        await refused[0].is_starting.wait()
        life.claude.refuse_connect(NO_CONVERSATION)
        turn = turn_frame(2)
        holder.send(turn)
        await holder.taken(turn.id)
        refused[0].may_refuse.set()
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        ((number, name, text), _) = [event for event in holder.events() if event[0] == 2]
        assert (number, name) == (2, "error")
        assert NO_CONVERSATION in text
        assert sent(holder, FailFrame) == []
        # The turn's own connect resumes the conversation, which the refusal left as it was.
        assert life.claude.session_id == stored


class _HeldClient:
    """A client whose process starts, and ends, once the test lets it; one cancelled as it ends is ``cut``."""

    def __init__(self, client: ClaudeSDKClient, *, holds_connect: bool) -> None:
        self._client = client
        self._holds_connect = holds_connect
        self.is_starting = asyncio.Event()
        self.is_ending = asyncio.Event()
        self.may_end = asyncio.Event()
        self.is_cut = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def connect(self) -> None:
        self.is_starting.set()
        if not self._holds_connect:
            await self._client.connect()
            return
        try:
            await asyncio.Event().wait()
        finally:
            await self._end()

    async def disconnect(self) -> None:
        await self._end()
        await self._client.disconnect()

    async def _end(self) -> None:
        self.is_ending.set()
        try:
            await self.may_end.wait()
        except asyncio.CancelledError:
            self.is_cut = True
            raise


@pytest.mark.parametrize("holds_connect", [True, False])
@asynchronous
async def test_a_shutdown_waits_for_the_end_of_the_claude_code_a_rewind_started(holds_connect: bool) -> None:
    session = Session(Path.cwd())
    clients: list[_HeldClient] = []

    def make_client(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
        clients.append(_HeldClient(claude.client(options), holds_connect=holds_connect))
        return clients[-1]

    async with an_attached_life(make_client, CHECKPOINTS) as (life, holder):
        life.claude.answer("rewind_files", {})
        holder.send(RewindFrame(id="r-1", turn=2))
        await until(lambda: clients)
        (client,) = clients
        await (client.is_starting if holds_connect else client.is_ending).wait()
        holder.send(ShutdownFrame(id="end"))
        await until(lambda: life.engine._is_ending)
        await let_run(20)
        assert not client.is_cut
        assert sent(holder, ShutdownResultFrame) == []
        client.may_end.set()
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        assert lines("last-rewind") == ["2 true 2"]
        assert lines("turns") == [f"1 {session.first}", f"2 {session.second}"]
        await life.running


@asynchronous
async def test_a_turn_stopped_as_its_conversation_is_resumed_leaves_it_to_the_next_turn() -> None:
    session = Session(Path.cwd())
    clients: list[_HeldClient] = []

    def make_client(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
        client = claude.client(options)
        if clients:
            return client
        clients.append(_HeldClient(client, holds_connect=True))
        return clients[-1]

    async with an_attached_life(make_client) as (life, holder):
        holder.send(credentials("c-1"), turn_frame(3))
        await until(lambda: clients)
        await clients[0].is_starting.wait()
        holder.send(InterruptFrame(id="stop", turn=3))
        await holder.next(TurnDoneFrame)
        holder.send(turn_frame(4))
        await let_run(20)
        assert len(life.clients) == 1
        clients[0].may_end.set()
        await life.next_message()
        assert resumed(life.clients[1].options) == (session.id, None)
        assert holder.events() == []
        assert [line.split(" ")[0] for line in lines("turns")] == ["1", "2", "4"]


# --- The conversation's acts beside the platform's tools -------------------------------------


@asynchronous
async def test_a_rewinds_claude_code_has_the_platforms_tools_as_they_were_described_before() -> None:
    session = Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        holder.send(credentials("c-1", enable_file_checkpointing=True))
        uuid = await a_turn_with_a_tool(life, holder, 3)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
        holder.send(call_result(await holder.next(CallFrame), "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame)

        await a_held_restore(life, holder)
        of_the_turn, of_the_rewind = (client.options for client in life.clients)
        assert of_the_rewind.mcp_servers == of_the_turn.mcp_servers
        assert of_the_rewind.hooks == of_the_turn.hooks
        assert of_the_rewind.settings == of_the_turn.settings
        assert of_the_rewind.can_use_tool == of_the_turn.can_use_tool
        assert await listed(life) == ["status"]
        assert len(sent(holder, DescribeFrame)) == 1
        life.claude.answer("rewind_files", {})
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=True)

        # The next turn's is told its own reach, and resumes the conversation as it stands.
        await a_turn_with_a_tool(life, holder, 4)
        assert len(sent(holder, DescribeFrame)) == 2
        assert resumed(life.clients[2].options) == (session.id, None)


@asynchronous
async def test_a_rewind_in_a_life_no_turn_ran_in_has_no_tool_and_asks_for_none() -> None:
    Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        await a_held_restore(life, holder)
        assert await listed(life) == []
        assert sent(holder, DescribeFrame) == []


@asynchronous
async def test_what_a_rewinds_claude_code_asks_ends_with_it() -> None:
    Session(Path.cwd())
    async with an_attached_life(frame=CHECKPOINTS) as (life, holder):
        holder.send(credentials("c-1", enable_file_checkpointing=True))
        life.claude.play(frames.result(await a_turn_with_a_tool(life, holder, 3)))
        await holder.next(TurnDoneFrame)
        before = asyncio.all_tasks()
        await a_held_restore(life, holder)
        assert await listed(life) == ["status"]
        # Nobody reads this one's messages, so none is waited for.
        async with asyncio.timeout(DEADLINE_SECONDS):
            await life.engine._drive.read_received()
        asked = [
            asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u")),
            asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="v", agent_id="k")),
            asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w")),
        ]
        await let_run(20)
        assert not any(question.done() for question in asked)
        life.claude.answer("rewind_files", {})
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=True)
        for question in asked:
            with pytest.raises(ConnectionError):
                await end_of(question)
        await until(lambda: asyncio.all_tasks() <= before)

        life.claude.play(frames.result(await a_turn_with_a_tool(life, holder, 4)))
        await holder.next(TurnDoneFrame, 2)
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []


@asynchronous
async def test_a_refused_rewind_leaves_the_running_claude_codes_call_to_be_sent() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        life.claude.play(frames.result(await a_turn_with_a_tool(life, holder, 3)))
        await holder.next(TurnDoneFrame)
        life.claude.play(frames.text_delta("a"))
        asked = await holder.next(EngineTurnFrame)
        # The call waits for the number of the turn Claude Code began.
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=ENGINE_IN_TURN)
        holder.send(TurnOpenedFrame(seq=asked.seq, turn=4))
        call = await holder.next(CallFrame)
        assert call.turn == 4
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)


@asynchronous
async def test_a_rewind_after_a_turn_stopped_in_its_call_goes_on_from_the_cut_with_its_own_calls() -> None:
    session = Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        holder.send(credentials("c-1"))
        uuid = await a_turn_with_a_tool(life, holder, 3)
        left = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
        stopped = await holder.next(CallFrame)
        holder.send(InterruptFrame(id="stop", turn=3))
        await until(lambda: life.claude.requests)
        life.claude.play(frames.interrupted_result(uuid))
        await holder.next(TurnDoneFrame)

        holder.send(RewindFrame(id="r-1", turn=2))
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", files_restored=False)
        with pytest.raises(ConnectionError):
            await end_of(left)
        # The platform's result of a call whose Claude Code is gone.
        holder.send(call_result(stopped, "late"))

        await a_turn_with_a_tool(life, holder, 4)
        assert resumed(life.clients[1].options) == (session.id, None)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="v"))
        call = await holder.next(CallFrame, 2)
        assert call.turn == 4
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)


@asynchronous
async def test_a_new_conversation_after_a_refused_resume_has_its_turns_tools() -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        life.claude.refuse_connect(NO_CONVERSATION)
        holder.send(credentials("c-1"))
        await a_turn_with_a_tool(life, holder, 3)
        assert [client.options.resume is None for client in life.clients] == [False, True]
        assert len(sent(holder, DescribeFrame)) == 1


@pytest.mark.parametrize("is_restart_first", [True, False])
@asynchronous
async def test_a_rewind_beside_a_restart_is_made_and_so_is_the_next(is_restart_first: bool) -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        await life.acted()
        restart, rewind = credentials("c-2", model="two"), RewindFrame(id="r-1", turn=2)
        holder.send(*((restart, rewind) if is_restart_first else (rewind, restart)), RewindFrame(id="r-2", turn=1))
        for id_ in ("r-1", "r-2"):
            assert await result_of(holder, id_) == RewindResultFrame(id=id_, files_restored=False)
        await life.acted()
        assert life.disconnects() == len(life.clients) == (2 if is_restart_first else 1)


class _SlowClient:
    """A client that connects once the test lets it, to a Claude Code that begins a turn of its own at once."""

    def __init__(self, client: ClaudeSDKClient, claude: ScriptedClaude) -> None:
        self._client = client
        self._claude = claude
        self.is_starting = asyncio.Event()
        self.may_start = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def connect(self) -> None:
        self.is_starting.set()
        await self.may_start.wait()
        await self._client.connect()
        self._claude.play(frames.state_changed("running"), frames.echo("own-1", "a prompt of its own"))


@asynchronous
async def test_a_rewind_taken_as_claude_code_restarts_is_checked_on_the_one_that_started() -> None:
    Session(Path.cwd())
    slow: list[_SlowClient] = []

    def make_client(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
        if options.model != "two":
            return claude.client(options)
        slow.append(_SlowClient(claude.client(options), claude))
        return slow[-1]

    async with an_attached_life(make_client) as (life, holder):
        holder.send(credentials("c-1"))
        await run_turn(life, holder, 3)
        holder.send(credentials("c-2", model="two"))
        await until(lambda: slow)
        await slow[0].is_starting.wait()
        holder.send(RewindFrame(id="r-1", turn=2))
        await until(lambda: len(life.engine._acts) == 2)
        await let_run(20)
        assert not Path("last-rewind").exists()
        slow[0].may_start.set()
        assert await result_of(holder, "r-1") == RewindResultFrame(id="r-1", error=ENGINE_IN_TURN)
        await holder.next(EngineTurnFrame)
        assert life.disconnects() == 1


@pytest.mark.parametrize("agent_id", [None, "k"])
@pytest.mark.parametrize("is_call", [True, False])
@pytest.mark.parametrize("is_shutdown", [True, False])
@asynchronous
async def test_what_claude_code_asks_past_its_unread_messages_ends_with_it(
    agent_id: str | None, is_call: bool, is_shutdown: bool
) -> None:
    Session(Path.cwd())
    async with an_attached_life() as (life, holder):
        holder.send(credentials("c-1"))
        uuid = await a_turn_with_a_tool(life, holder, 3)
        if not is_shutdown:
            life.claude.play(frames.result(uuid))
            await holder.next(TurnDoneFrame)
            await life.acted()
        # The drive is busy, as while a frame's write waits: what Claude Code sends meanwhile stays unread.
        async with life.engine._drive._one_at_a_time:
            life.claude.play(frames.state_changed("idle"))
            asked = asyncio.create_task(
                life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id=agent_id)
                if is_call
                else life.claude.ask_permission("Bash", {}, tool_use_id="u", agent_id=agent_id)
            )
            await let_run(20)
            holder.send(ShutdownFrame(id="end") if is_shutdown else credentials("c-2", model="two"))
            with pytest.raises(ConnectionError):
                await end_of(asked)
        if is_shutdown:
            assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        else:
            await run_turn(life, holder, 4)
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []


# --- The redaction --------------------------------------------------------------------------


def placing(secret: str) -> CredentialsFrame:
    Path("creds").mkdir(exist_ok=True)
    Path("creds/A_TOKEN").write_text(secret)
    Path("creds/A_REGION").write_text("reply")
    return CredentialsFrame(id="c-1", signin=ConnectionSignin(way="key", label="Key"), secret=["A_TOKEN"], options={})


@asynchronous
async def test_a_shutdown_redacts_the_secrets_placed_where_the_start_says_so() -> None:
    session = Session(Path.cwd())
    session.script.user(f"it is {SECRET}")
    async with an_attached_life(frame=REDACTING) as (life, holder):
        holder.send(placing(SECRET))
        await holder.taken("c-1")
        assert lines("placed-values") == [f'"{SECRET}"']
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await life.running
    kept = session.script.path.read_text()
    assert SECRET not in kept
    assert "it is [REDACTED]" in kept
    # A value that is no secret stays.
    assert '"reply"' in kept
    assert not Path("placed-values").exists()


@asynchronous
async def test_a_transcript_is_kept_as_it_is_where_the_start_does_not_say_so() -> None:
    session = Session(Path.cwd())
    session.script.user(f"it is {SECRET}")
    async with an_attached_life() as (life, holder):
        holder.send(placing(SECRET))
        await holder.taken("c-1")
        assert not Path("placed-values").exists()
        holder.send(ShutdownFrame(id="end"))
        await holder.to_the_end()
        await life.running
    assert SECRET in session.script.path.read_text()


def test_a_shutdown_says_what_it_could_not_redact_and_leaves_it_owed(home: Path) -> None:
    failure = owe_what_cannot_be_redacted(home)

    @asynchronous
    async def run() -> None:
        async with an_attached_life(frame=REDACTING) as (life, holder):
            holder.send(ShutdownFrame(id="end"))
            error = FrameError(code="transcript_redaction_failed", message=failure)
            assert await holder.to_the_end() == ShutdownResultFrame(id="end", errors=[error])
            await life.running

    run()
    assert lines("placed-values") == [f'"{SECRET}"']
