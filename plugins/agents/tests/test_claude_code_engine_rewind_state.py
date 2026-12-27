"""How far a rewind got, read from the home its engine left."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.commands import RewindState
from tai42_agents.claude_code.engine.rewind_record import RewindRecord
from tai42_agents.claude_code.engine.rewind_state import rewind_state
from tai42_agents.claude_code.engine.turns_ledger import TurnsLedger


@pytest.fixture
def turns(tmp_path: Path) -> TurnsLedger:
    """The ledger of a home whose conversation has two turns."""
    turns = TurnsLedger(tmp_path)
    turns.record_sent_turn(1, "first")
    turns.record_sent_turn(2, "second")
    return turns


@pytest.mark.usefixtures("turns")
def test_the_state_is_none_where_no_record_stands(tmp_path: Path) -> None:
    assert rewind_state(tmp_path, 2) is RewindState.NONE


@pytest.mark.usefixtures("turns")
def test_the_state_is_none_where_the_record_is_of_another_turn(tmp_path: Path) -> None:
    RewindRecord(tmp_path).begin(1, files_restored=True)
    assert rewind_state(tmp_path, 2) is RewindState.NONE


@pytest.mark.usefixtures("turns")
@pytest.mark.parametrize("files_are_over", [False, True])
def test_a_rewind_is_pending_until_the_conversation_is_cut(tmp_path: Path, files_are_over: bool) -> None:
    record = RewindRecord(tmp_path)
    begun = record.begin(2, files_restored=True)
    if files_are_over:
        record.end_files(begun)
    assert rewind_state(tmp_path, 2) is RewindState.PENDING


@pytest.mark.parametrize("is_done", [False, True])
def test_the_state_is_none_where_a_turn_followed_the_rewind(tmp_path: Path, turns: TurnsLedger, is_done: bool) -> None:
    record = RewindRecord(tmp_path)
    record.end_files(record.begin(2, files_restored=True))
    if is_done:
        turns.cut_before(2)
    turns.record_sent_turn(3, "third")
    assert rewind_state(tmp_path, 2) is RewindState.NONE


@pytest.mark.parametrize(
    ("files_restored", "state"), [(True, RewindState.DONE_WITH_FILES), (False, RewindState.DONE_WITHOUT_FILES)]
)
def test_a_rewind_is_done_with_the_cut(
    tmp_path: Path, turns: TurnsLedger, files_restored: bool, state: RewindState
) -> None:
    record = RewindRecord(tmp_path)
    record.end_files(record.begin(2, files_restored=files_restored))
    turns.cut_before(2)
    assert rewind_state(tmp_path, 2) is state
