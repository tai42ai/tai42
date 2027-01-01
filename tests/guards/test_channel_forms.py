"""A form is checked against its channel before the channel is asked to draw it, whichever door sends it."""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.guarded_paths import unguarded_doors
from _whole_repo_checks.source_calls import product_calls

ROOT = Path(__file__).resolve().parents[2]

_CHECK = "tai42_skeleton.interactions.form_schema.check_channel_form"
# The two methods by which a channel sends.
_SENDS = {"deliver", "notify"}


def test_every_channel_send_checks_its_form() -> None:
    doors = [call for call in product_calls(ROOT) if call.methods(_SENDS)]
    assert doors
    open_doors = unguarded_doors(ROOT, {door.door for door in doors}, {_CHECK})
    unguarded = [
        DoorBehaviour.CHANNEL_FORM_CHECK.unguarded(
            door.door, door.place, "sends on a channel what check_channel_form never read"
        )
        for door in doors
        if door.door in open_doors
    ]
    report = door_report(ROOT, DoorBehaviour.CHANNEL_FORM_CHECK, unguarded)
    assert not report, report
