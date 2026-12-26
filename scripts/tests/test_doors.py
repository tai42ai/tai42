"""Unguarded doors judged against a made-up allow-list."""

from __future__ import annotations

from pathlib import Path

import pytest

from _whole_repo_checks.allow_list import allow_list_file, how_to_allow
from _whole_repo_checks.doors import DoorBehaviour, door_report

_SEAM = DoorBehaviour.ROUTE_SEAM
_ALLOWED = "allowed route-seam: app.own -- it adds no route\nallowed command-errors: tai run -- it has none\n"


def _root(tmp_path: Path, allowed: str) -> Path:
    path = tmp_path / allow_list_file("doors")
    path.parent.mkdir(parents=True)
    path.write_text(allowed, encoding="utf-8")
    return tmp_path


def test_an_allowed_door_passes_and_an_entry_of_another_behaviour_is_left_alone(tmp_path: Path) -> None:
    root = _root(tmp_path, _ALLOWED)
    assert door_report(root, _SEAM, [_SEAM.unguarded("app.own", "app.py:3", "a route beside it")]) == ""


def test_an_unguarded_door_and_an_allowed_one_that_is_gone_are_reported(tmp_path: Path) -> None:
    root = _root(tmp_path, _ALLOWED)
    report = door_report(root, _SEAM, [_SEAM.unguarded("app.open", "app.py:9", "a route beside it")])
    assert report.splitlines() == [
        "app.py:9: a route beside it [route-seam: app.open]",
        how_to_allow("doors"),
        f"gone: allowed route-seam: app.own -- it adds no route (remove it from {allow_list_file('doors')})",
    ]


def test_an_entry_of_no_known_behaviour_is_refused(tmp_path: Path) -> None:
    root = _root(tmp_path, "allowed route-seem: app.own -- it adds no route\n")
    with pytest.raises(ValueError, match="route-seem"):
        door_report(root, _SEAM, [])
