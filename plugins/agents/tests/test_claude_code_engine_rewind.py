"""The rewind: its checks with each refusal's text, the act and what each failure leaves, the act asked again."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest
from claude_agent_sdk import ClaudeSDKClient, ProcessError

from tai42_agents.claude_code.engine.control_request import RequestUnansweredError
from tai42_agents.claude_code.engine.conversation import ConnectPoint
from tai42_agents.claude_code.engine.rewind import Rewinder, RewindRefused
from tai42_agents.claude_code.engine.rewind_state import rewind_state

from ._claude_conversation_home import ConversationHome, Files
from ._claude_sdk_fake import Connected, Disconnected, Requested
from ._waits import let_run

ENGINE_IN_TURN = "the engine is running a turn of its own: rewind once it ends"
NO_POINT = (
    "turn 2 has no point in the engine's conversation: the conversation was cleared since, or Claude Code showed the "
    "kind no message of it; name another turn"
)
BY_A_COMPACTION = (
    "turn 2 has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only its "
    "summary and the last messages before it; name another turn"
)
BY_A_CUT = "turn 2 has no point in the conversation Claude Code resumes: a rewind dropped it; name another turn"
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

    def records(self) -> list[dict[str, Any]]:
        """The records of where the conversation ends, in the transcript's order."""
        lines = self.script.path.read_text(encoding="utf-8").split("\n")
        return [record for record in map(json.loads, filter(None, lines)) if record["type"] == "last-prompt"]

    def cut_record(self, point: str | None, cut_entry: str) -> dict[str, Any]:
        """The record a rewind appends, as Claude Code's own rewind writes it."""
        return {
            "type": "last-prompt",
            "leafUuid": point,
            "explicit": True,
            "rewound": True,
            "cutUuid": cut_entry,
            "sessionId": self.script.conversation_id,
        }


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RewindHome:
    home = RewindHome(tmp_path, monkeypatch)
    home.store_scripted_id()
    home.claude.answer("rewind_files", {})
    return home


# --- The act --------------------------------------------------------------------------------


def test_a_rewind_restores_the_files_and_cuts_the_conversation(home: RewindHome) -> None:
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    home.run_turn(3)
    home.turns.record_unopened("the-engines-own")

    assert home.rewind(2) is True

    # The record stands before anything moves.
    assert [files["last-rewind"] for files in home.disconnects] == [["2 true 3"]]
    assert home.claude.requests == [{"subtype": "rewind_files", "user_message_id": second}]
    assert [type(act) for act in home.claude.acts] == [Connected, Requested, Disconnected]
    assert home.connects() == [home.script.conversation_id]
    assert home.records() == [home.cut_record(point, second)]
    assert home.files() == {
        "sdk-session-id": [home.script.conversation_id],
        "last-rewind": ["2 true 3", "files"],
        "turns": [f"1 {first}"],
    }


def test_a_rewind_without_checkpoints_cuts_the_conversation_alone(home: RewindHome) -> None:
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)

    assert home.rewind(2, files_checkpointed=False) is False

    assert len(home.disconnects) == 1
    assert home.claude.acts == []
    assert home.files()["last-rewind"] == ["2 false 2", "files"]
    assert home.records() == [home.cut_record(point, second)]
    assert home.files()["turns"] == [f"1 {first}"]


def test_a_rewind_to_the_first_turn_cuts_to_the_empty_conversation(home: RewindHome) -> None:
    first, _ = home.run_turn(1)
    assert home.rewind(1) is True
    assert home.records() == [home.cut_record(None, first)]
    assert home.files()["turns"] == []
    assert home.files()["sdk-session-id"] == [home.script.conversation_id]


def test_a_rewind_to_a_first_turn_after_a_start_hook_cuts_to_the_empty_conversation(home: RewindHome) -> None:
    home.script.attachment("hook_additional_context")
    first, _ = home.run_turn(1)
    home.rewind(1)
    assert home.records() == [home.cut_record(None, first)]


def test_a_rewind_to_a_message_taken_in_during_a_turn_names_the_message_and_cuts_its_attachment(
    home: RewindHome,
) -> None:
    home.run_turn(1)
    point = home.script.user("the-engines-own")
    attachment = home.script.queued_command("two", source_uuid="the-message")
    home.turns.record_sent_turn(2, "the-message")
    home.script.assistant("both")

    home.rewind(2)

    assert home.claude.requests == [{"subtype": "rewind_files", "user_message_id": "the-message"}]
    assert home.records() == [home.cut_record(point, attachment)]
    assert len(home.files()["turns"]) == 1


def test_a_second_rewind_restores_on_a_plain_resume_and_appends_its_own_record(home: RewindHome) -> None:
    first, first_end = home.run_turn(1)
    second, second_end = home.run_turn(2)
    third, _ = home.run_turn(3)
    home.rewind(3)

    home.rewind(2)

    stored = home.script.conversation_id
    assert home.connects() == [stored, stored]
    assert home.records() == [home.cut_record(second_end, third), home.cut_record(first_end, second)]
    assert home.files()["turns"] == [f"1 {first}"]
    assert home.files()["last-rewind"] == ["2 true 2", "files"]

    home.connect()
    assert home.connects()[-1] == stored


def test_the_cut_is_the_record_then_the_turns(home: RewindHome, monkeypatch: pytest.MonkeyPatch) -> None:
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    seen: list[tuple[list[dict[str, Any]], list[str]]] = []
    cut_before = home.turns.cut_before

    def watch(turn: int) -> None:
        seen.append((home.records(), home.files()["turns"]))
        cut_before(turn)

    monkeypatch.setattr(home.turns, "cut_before", watch)

    home.rewind(2)

    assert seen == [([home.cut_record(point, second)], [f"1 {first}", f"2 {second}"])]
    assert home.files()["turns"] == [f"1 {first}"]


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


def cut_to_nothing(home: RewindHome) -> bool:
    first, _ = home.run_turn(1)
    home.run_turn(2)
    home.conversation.cut(None, first)
    return False


REFUSALS = [
    (running, ENGINE_IN_TURN),
    (without_an_entry, NO_MESSAGE),
    (behind_a_compaction, BY_A_COMPACTION),
    (cut_to_nothing, BY_A_CUT),
]


@pytest.mark.parametrize(("arrange", "text"), REFUSALS)
def test_a_rewind_that_cannot_be_made_is_refused_before_anything_moves(
    home: RewindHome, arrange: Callable[[RewindHome], bool], text: str
) -> None:
    engine_in_turn = arrange(home)
    home.record.begin(7, files_restored=True)
    before = (home.files(), home.script.path.read_bytes())

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2, engine_in_turn=engine_in_turn)

    assert (refused.value.error.code, refused.value.error.message) == ("rewind_refused", text)
    assert str(refused.value) == text
    assert not home.moved()
    # The record of another turn's act is no part of this one.
    assert (home.files(), home.script.path.read_bytes()) == before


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
    assert home.files()["last-rewind"] == ["2 true 2"]
    assert rewind_state(home.engine_home, 2) == "pending"

    home.next_life()
    home.claude.answer("rewind_files", {})
    assert home.rewind(2) is True
    assert rewind_state(home.engine_home, 2) == "done true"


def test_a_restore_the_sdk_gave_up_on_raises_and_leaves_the_act_begun(home: RewindHome) -> None:
    home.run_turn(1)
    home.run_turn(2)
    home.claude.never_answer("rewind_files")

    with pytest.raises(RequestUnansweredError, match=r"^Control request timeout: rewind_files$"):
        home.rewind(2)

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


def test_an_append_that_fails_raises_and_leaves_the_act_begun(home: RewindHome) -> None:
    first, _ = home.run_turn(1)
    second, _ = home.run_turn(2)
    home.script.path.chmod(0o444)

    with pytest.raises(PermissionError):
        home.rewind(2)

    assert home.files()["last-rewind"] == ["2 true 2", "files"]
    assert home.files()["turns"] == [f"1 {first}", f"2 {second}"]
    assert home.records() == []
    assert rewind_state(home.engine_home, 2) == "pending"


def test_an_engine_that_ends_between_the_two_writes_appends_the_record_again(
    home: RewindHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)

    def die(turn: int) -> NoReturn:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(home.turns, "cut_before", die)
        with pytest.raises(SystemExit):
            home.rewind(2)
    assert home.records() == [home.cut_record(point, second)]
    assert rewind_state(home.engine_home, 2) == "pending"

    home.next_life()
    assert home.rewind(2) is True

    assert len(home.claude.requests) == 1
    assert home.records() == [home.cut_record(point, second)] * 2
    assert home.files()["turns"] == [f"1 {first}"]
    assert rewind_state(home.engine_home, 2) == "done true"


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
    _, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    home.record.end_files(home.record.begin(2, files_restored=True))

    assert home.rewind(2) is True

    assert home.claude.acts == []
    assert home.records() == [home.cut_record(point, second)]
    assert len(home.files()["turns"]) == 1


def test_the_files_are_restored_again_where_a_turn_followed_an_unfinished_rewind(home: RewindHome) -> None:
    first, point = home.run_turn(1)
    second, _ = home.run_turn(2)
    home.record.end_files(home.record.begin(2, files_restored=True))
    home.run_turn(3)

    assert home.rewind(2) is True

    assert home.claude.requests == [{"subtype": "rewind_files", "user_message_id": second}]
    assert home.records() == [home.cut_record(point, second)]
    assert home.files()["turns"] == [f"1 {first}"]
    assert home.files()["last-rewind"] == ["2 true 3", "files"]


def test_a_finished_rewind_a_turn_followed_is_no_result_of_the_same_one_asked_again(home: RewindHome) -> None:
    _, point = home.run_turn(1)
    home.run_turn(2)
    home.rewind(2)
    home.script.last = point
    home.run_turn(3)
    before, acts = home.files(), len(home.claude.acts)

    with pytest.raises(RewindRefused) as refused:
        home.rewind(2)

    assert refused.value.error.message == NO_POINT
    assert (home.files(), len(home.claude.acts)) == (before, acts)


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
        await let_run(5)
        assert not rewinding.done()
        may_end.set()
        with pytest.raises(asyncio.CancelledError if failure is None else OSError):
            await rewinding

    asyncio.run(run())
    assert home.files()["last-rewind"] == ["2 true 2"]
