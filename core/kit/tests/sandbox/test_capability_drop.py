"""A host command left no capability by ``setpriv``: the bounding set emptied only where the caller is root."""

from __future__ import annotations

import os

import pytest

from tai42_kit.sandbox.capability_drop import command_without_capabilities


@pytest.mark.parametrize(("uid", "bounding"), [(1000, []), (0, ["--bounding-set=-all"])])
def test_the_command_drops_every_capability_the_caller_may_drop(
    monkeypatch: pytest.MonkeyPatch, uid: int, bounding: list[str]
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: uid)

    command = command_without_capabilities("/bin/sp", ["sh", "-c", "echo $0", "x"])

    assert command == [
        "/bin/sp",
        *bounding,
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--no-new-privs",
        "--",
        "sh",
        "-c",
        "echo $0",
        "x",
    ]
