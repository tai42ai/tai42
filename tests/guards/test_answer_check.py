"""An answer is checked against its question before the store records it, whichever door it came by."""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.guarded_paths import unguarded_doors
from _whole_repo_checks.source_calls import product_calls

ROOT = Path(__file__).resolve().parents[2]

_CHECK = "tai42_skeleton.interactions.answer_check.check_answer"


def test_every_recorded_answer_is_checked() -> None:
    doors = [call for call in product_calls(ROOT) if call.methods({"record_answer"})]
    assert doors
    open_doors = unguarded_doors(ROOT, {door.door for door in doors}, {_CHECK})
    unguarded = [
        DoorBehaviour.ANSWER_CHECK.unguarded(door.door, door.place, "records an answer that check_answer never read")
        for door in doors
        if door.door in open_doors
    ]
    report = door_report(ROOT, DoorBehaviour.ANSWER_CHECK, unguarded)
    assert not report, report
