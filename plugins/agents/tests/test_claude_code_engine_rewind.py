"""The rewind: its checks with each refusal's text, the act and what each failure leaves, the act asked again."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import pytest
from claude_agent_sdk import ClaudeSDKClient, ProcessError

from tai42_agents.claude_code.engine.conversation import ConnectPoint
from tai42_agents.claude_code.engine.rewind import Rewinder, RewindRefused
from tai42_agents.claude_code.engine.rewind_state import rewind_state

from ._claude_conversation_home import ConversationHome, Files
from ._claude_sdk_fake import Connected, Disconnected, Requested

ENGINE_IN_TURN = "the engine is running a turn of its own: rewind once it ends"
NO_POINT = (
    "turn 2 has no point in the engine's conversation: the conversation was cleared since, or Claude Code showed the "
    "kind no message of it; name another turn"
)
OFF_THE_CHAIN = (
    "turn 2 has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only its "
    "summary, or its message was never answered; name another turn"
)
NO_MESSAGE = "the transcript holds no message of turn 2"
NO_CHECKPOINT = "No file checkpoint found for this message."


class RewindHome(ConversationHome):
    """A conversation's home whose rewinds a test asks."""

    def next_life(self) -> None:
        super().next_life()
        self.rewinder = Rewinder(conversation=self.conversation, turns=self.turns, record=self.record)
        #: The files as each disconnect of the engine's own client found them.
        self.disconnects: list[Files] = []

    async def disconnect(self) -> None:
        self.disconnects.append(self.files())

    def rewind(self, turn: int, *, files_checkpointed: bool = True, engine_in_turn: bool = False) -> bool:
        return asyncio.run(
            self.rewinder.rewind(
                turn,
                files_checkpointed=files_checkpointed,
                engine_in_turn=engine_in_turn,
                disconnect=self.disconnect,
                make_client=self.client,
            )
        )

    def moved(self) -> bool:
        return bool(self.disconnects or self.claude.acts)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RewindHome:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = RewindHome(tmp_path)
    home.store_scripted_id()
    home.claude.answer("rewind_files", {})
    return home


# --- The act --------------------------------------------------------------------------------


def test_a_rewind_restores_the_files_and_cuts_the_conversation(home: RewindHome) -> None:
    first, _ = home.run_turn(1)
    second, _ = home.run_turn(2)
    home.run_turn(3)
    home.turns.record_unopened("the-engines-own")

    assert home.rewind(2) is True

    # The record stands before anything moves.
    assert [files["last-rewind"] for files in home.disconnects] == [["2 true"]]
    assert home.claude.requests == [{"subtype": "rewind_files", "user_message_id": second}]
    assert [type(act) for act in home.claude.acts] == [Connected, Requested, Disconnected]
    assert home.connects() == [(home.script.conversation_id, None)]
    assert home.files() == {
        "sdk-session-id": [home.script.conversation_id],
        "last-rewind": ["2 true", "files"],
        "turns": [f"1 {first}", f"cut {second}"],
    }


def test_a_rewind_without_checkpoints_cuts_the_conversation_alone(home: RewindHome) -> None:
    first, _ = home.run_turn(1)
    second, _ = home.run_turn(2)

    assert home.rewind(2, files_checkpointed=False) is False

    assert len(home.disconnects) == 1
    assert home.claude.acts == []
    assert home.files()["last-rewind"] == ["2 false", "files"]
    assert home.files()["turns"] == [f"1 {first}", f"cut {second}"]


def test_a_rewind_to_the_first_turn_cuts_to_nothing(home: RewindHome) -> None:
    home.run_turn(1)
    assert home.rewind(1) is True
    assert home.files()["turns"] == ["cut empty"]


def test_a_rewind_to_a_message_taken_in_during_a_turn_names_the_message(home: RewindHome) -> None:
    home.run_turn(1)
    home.script.user("the-engines-own")
    home.script.queued_command("two", source_uuid="the-message")
    home.turns.record_sent_turn(2, "the-message")
    home.script.assistant("both")

    home.rewind(2)

    assert home.claude.requests == [{"subtype": "rewind_files", "user_message_id": "the-message"}]
    assert home.files()["turns"][-1] == "cut the-message"


def test_a_second_rewind_restores_at_the_cut_that_stands_and_replaces_it(home: RewindHome) -> None:
    first, first_end = home.run_turn(1)
    second, second_end = home.run_turn(2)
    home.run_turn(3)
    home.rewind(3)

    home.rewind(2)

    stored = home.script.conversation_id
    assert home.connects() == [(stored, None), (stored, second_end)]
    assert home.files()["turns"] == [f"1 {first}", f"cut {second}"]
    assert home.files()["last-rewind"] == ["2 true", "files"]

    home.connect()
    assert home.connects()[-1] == (stored, first_end)


# --- The refusals ---------------------------------------------------------------------------


def running(home: RewindHome) -> bool:
    home.run_turn(1)
    home.run_turn(2)
    return True


def without_an_entry(home: RewindHome) -> bool:
    home.run_turn(1)
    home.turns.record_sent_turn(2, "no-entry-holds-it")
    return False


def behind_a_compaction(home: RewindHome) -> bool:
    home.run_turn(1)
    home.run_turn(2)
    home.script.compaction("what was said")
    home.run_turn(3)
    return False


def never_answered(home: RewindHome) -> bool:
    home.run_turn(1)
    # The second of two messages Claude Code took in and left unanswered has the first as its point.
    home.script.queued_command("one more", source_uuid="another")
    home.script.queued_command("two", source_uuid="the-message")
    home.turns.record_sent_turn(2, "the-message")
    return False


REFUSALS = [
    (running, ENGINE_IN_TURN),
    (without_an_entry, NO_MESSAGE),
    (behind_a_compaction, OFF_THE_CHAIN),
    (never_answered, OFF_THE_CHAIN),
]


@pytest.mark.parametrize(("arrange", "text"), REFUSALS)
def test_a_rewind_that_cannot_be_made_is_refused_before_anything_moves(
    home: RewindHome, arrange: Callable[[RewindHome], bool], text: str
) -> None:
    engine_in_turn = arrange(home)
    home.record.begin(7, files_restored=True)
    before = home.files()

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2, engine_in_turn=engine_in_turn)

    assert (refused.value.error.code, refused.value.error.message) == ("rewind_refused", text)
    assert str(refused.value) == text
    assert not home.moved()
    # The record of another turn's act is no part of this one.
    assert home.files() == before


@pytest.mark.parametrize(("arrange", "text"), REFUSALS)
def test_a_refusal_of_an_act_asked_again_gives_it_up(
    home: RewindHome, arrange: Callable[[RewindHome], bool], text: str
) -> None:
    engine_in_turn = arrange(home)
    home.record.begin(2, files_restored=True)

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2, engine_in_turn=engine_in_turn)

    assert str(refused.value) == text
    assert not home.moved()
    assert "last-rewind" not in home.files()


def test_a_rewind_to_a_turn_with_no_line_is_refused(home: RewindHome) -> None:
    home.run_turn(1)
    before = home.files()

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2)

    assert str(refused.value) == NO_POINT
    assert not home.moved()
    assert home.files() == before


def test_a_restore_claude_code_refuses_refuses_the_rewind(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    before = home.files()
    home.claude.refuse("rewind_files", NO_CHECKPOINT)

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2)

    assert refused.value.error.message == NO_CHECKPOINT
    assert isinstance(home.claude.acts[-1], Disconnected)
    assert home.files() == before


def test_a_resume_claude_code_refuses_refuses_the_rewind(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    before = home.files()
    home.claude.refuse_connect("No conversation found with session ID: an-id")

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2)

    assert refused.value.error.message == (
        "Claude Code returned an error result: No conversation found with session ID: an-id (exit code: 1)"
    )
    assert home.files() == before


# --- An act that did not end ----------------------------------------------------------------


def assert_pending_then_done(home: RewindHome) -> None:
    """The act stands begun, its files not over, and the same rewind on a next engine ends it."""
    assert home.files()["last-rewind"] == ["2 true"]
    assert rewind_state(home.engine_home, 2) == "pending"

    home.next_life()
    home.claude.answer("rewind_files", {})
    assert home.rewind(2) is True
    assert rewind_state(home.engine_home, 2) == "done true"


def test_a_restore_the_sdk_gave_up_on_raises_and_leaves_the_act_begun(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    home.claude.never_answer("rewind_files")

    with pytest.raises(Exception, match=r"^Control request timeout: rewind_files$") as raised:
        home.rewind(2)

    assert type(raised.value) is Exception
    assert isinstance(home.claude.acts[-1], Disconnected)
    assert_pending_then_done(home)


def test_a_process_lost_under_the_restore_raises_and_leaves_the_act_begun(
    home: RewindHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.run_turn(1)
    home.run_turn(2)

    async def lose(client: ClaudeSDKClient, message: str) -> NoReturn:
        raise ProcessError("the process died", exit_code=1)

    with monkeypatch.context() as patch:
        patch.setattr(ClaudeSDKClient, "rewind_files", lose)
        with pytest.raises(ProcessError, match="the process died"):
            home.rewind(2)

    assert_pending_then_done(home)


def test_a_connect_that_fails_otherwise_raises_and_leaves_the_act_begun(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    home.claude.refuse_connect(ProcessError("the process died", exit_code=1))

    with pytest.raises(ProcessError, match="the process died"):
        home.rewind(2)

    assert_pending_then_done(home)


def test_a_disconnect_that_fails_raises_and_leaves_the_act_begun(
    home: RewindHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.run_turn(1)
    home.run_turn(2)

    async def fail() -> NoReturn:
        raise OSError("the disconnect failed")

    with monkeypatch.context() as patch:
        patch.setattr(home, "disconnect", fail)
        with pytest.raises(OSError, match=r"^the disconnect failed$"):
            home.rewind(2)
    assert home.claude.acts == []

    assert_pending_then_done(home)


def test_a_client_that_cannot_be_made_raises_and_leaves_the_act_begun(
    home: RewindHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.run_turn(1)
    home.run_turn(2)

    def fail(point: ConnectPoint) -> NoReturn:
        raise ValueError("no options")

    with monkeypatch.context() as patch:
        patch.setattr(home, "client", fail)
        with pytest.raises(ValueError, match=r"^no options$"):
            home.rewind(2)

    assert_pending_then_done(home)


# --- The act asked again --------------------------------------------------------------------


@pytest.mark.parametrize("new_life", [False, True])
@pytest.mark.parametrize("checkpointed", [False, True])
def test_a_finished_rewind_asked_again_answers_its_result_and_moves_nothing(
    home: RewindHome, new_life: bool, checkpointed: bool
) -> None:
    home.run_turn(1)
    home.run_turn(2)
    home.rewind(2, files_checkpointed=checkpointed)
    if new_life:
        home.next_life()
    before, acts, disconnects = home.files(), len(home.claude.acts), len(home.disconnects)

    assert home.rewind(2, files_checkpointed=not checkpointed, engine_in_turn=True) is checkpointed

    assert (home.files(), len(home.claude.acts), len(home.disconnects)) == (before, acts, disconnects)


def test_a_rewind_whose_files_were_over_goes_on_to_the_cut(home: RewindHome) -> None:
    home.run_turn(1)
    second, _ = home.run_turn(2)
    home.record.end_files(home.record.begin(2, files_restored=True))

    assert home.rewind(2) is True

    assert home.claude.acts == []
    assert home.files()["turns"][-1] == f"cut {second}"


def test_a_rewind_to_another_turn_after_a_finished_one_is_an_act_of_its_own(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    home.run_turn(3)
    home.rewind(3)
    assert rewind_state(home.engine_home, 2) == "none"

    home.rewind(2)

    assert len(home.claude.requests) == 2
    assert rewind_state(home.engine_home, 2) == "done true"
    assert rewind_state(home.engine_home, 3) == "none"


# --- A rewind cancelled ---------------------------------------------------------------------


@pytest.mark.parametrize("failure", [None, OSError("it does not end")])
def test_a_rewind_cancelled_as_its_claude_code_ends_waits_for_that_end(
    home: RewindHome, monkeypatch: pytest.MonkeyPatch, failure: OSError | None
) -> None:
    home.run_turn(1)
    home.run_turn(2)
    is_ending, may_end = asyncio.Event(), asyncio.Event()
    disconnect = ClaudeSDKClient.disconnect

    async def disconnect_slowly(client: ClaudeSDKClient) -> None:
        is_ending.set()
        await may_end.wait()
        await disconnect(client)
        if failure is not None:
            raise failure

    monkeypatch.setattr(ClaudeSDKClient, "disconnect", disconnect_slowly)

    async def run() -> None:
        rewinding = asyncio.create_task(
            home.rewinder.rewind(
                2, files_checkpointed=True, engine_in_turn=False, disconnect=home.disconnect, make_client=home.client
            )
        )
        await is_ending.wait()
        rewinding.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not rewinding.done()
        may_end.set()
        with pytest.raises(asyncio.CancelledError if failure is None else OSError):
            await rewinding

    asyncio.run(run())
    assert home.files()["last-rewind"] == ["2 true"]
