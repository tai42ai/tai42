"""Every served app answers an error in the shared envelope, and every command passes the group that reports one.

What a command itself does with an error before the group sees it is not judged.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from tai42_cli.app import app
from tai42_cli.client import ApiError

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.served_apps import served_apps
from _whole_repo_checks.source_calls import product_calls

ROOT = Path(__file__).resolve().parents[2]


def test_every_served_app_answers_errors_in_the_shared_envelope() -> None:
    apps = served_apps(ROOT)
    assert apps
    installing = {id(call.scope) for call in product_calls(ROOT) if call.name == "install_error_handlers"}
    unguarded = [
        DoorBehaviour.ERROR_ENVELOPE.unguarded(
            app.call.door, app.call.place, f"{app.served_by} serves an app that never gets install_error_handlers"
        )
        for app in apps
        if id(app.call.scope) not in installing
    ]
    report = door_report(ROOT, DoorBehaviour.ERROR_ENVELOPE, unguarded)
    assert not report, report


def _leaf_commands(command: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    """Every command that has no subcommand, with the words that call it."""
    subcommands = getattr(command, "commands", None)
    if subcommands is None:
        yield path, command
        return
    for name, subcommand in subcommands.items():
        yield from _leaf_commands(subcommand, (*path, name))


def _run(words: tuple[str, ...]) -> tuple[Any, str]:
    """What ``tai <words>`` exits with, an escaped exception as itself, and what it writes to stderr."""
    errors = io.StringIO()
    with redirect_stderr(errors), redirect_stdout(io.StringIO()):
        try:
            app.main(args=list(words), prog_name="tai")
        except SystemExit as end:
            return end.code, errors.getvalue()
        except Exception as escaped:
            return escaped, errors.getvalue()
    return 0, errors.getvalue()


def test_an_error_every_command_lets_through_is_reported_by_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    reports = {
        "Error: no route\n": httpx.ConnectError("no route"),
        "Error (HTTP 503): refused\n": ApiError("refused", status_code=503),
    }
    # The commands read no local environment file here.
    monkeypatch.setattr("tai42_cli.app.load_boot_dotenv", lambda _path: None)
    leaves = list(_leaf_commands(app))
    assert leaves
    unguarded = []
    for words, command in leaves:
        # Without its parameters every command reaches its body with no arguments given.
        monkeypatch.setattr(command, "params", [])
        own_answers = []
        for message, error in reports.items():
            monkeypatch.setattr(command, "callback", Mock(side_effect=error))
            code, written = _run(words)
            if (code, written) != (1, message):
                own_answers.append(f"exits with {code!r} and writes {written!r} on {error!r}")
        if own_answers:
            door = f"tai {' '.join(words)}"
            unguarded.append(DoorBehaviour.COMMAND_ERRORS.unguarded(door, door, "; ".join(own_answers)))
    report = door_report(ROOT, DoorBehaviour.COMMAND_ERRORS, unguarded)
    assert not report, report
