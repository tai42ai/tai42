"""Every door drives a run that may wait for an answer through the shared visit.

The visit checks the whole request, cancels, resumes and starts in one order, and settles what comes back. A door that
runs a tool by itself settles a waiting run in its own way, or not at all.
"""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.source_calls import product_calls
from _whole_repo_checks.visit_starts import calls_outside_a_visit

ROOT = Path(__file__).resolve().parents[2]


def test_every_tool_run_starts_in_the_shared_visit() -> None:
    doors = [call for call in product_calls(ROOT) if call.methods({"run_tool"})]
    outside = calls_outside_a_visit(ROOT, doors)
    assert {door.place for door in doors} - {way.call.place for way in outside}
    unguarded = [DoorBehaviour.PARKABLE_RUN_SEAM.unguarded(way.call.door, way.call.place, way.what) for way in outside]
    report = door_report(ROOT, DoorBehaviour.PARKABLE_RUN_SEAM, unguarded)
    assert not report, report
