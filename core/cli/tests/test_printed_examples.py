"""Every example the ``tai`` help prints is copied off a terminal as one whole command."""

from __future__ import annotations

from collections.abc import Iterator

import click
import pytest

from tai42_cli import app as app_module

from .remote_harness import printed_examples


def _commands_with_an_example(command: click.Command, path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    if "Example:" in (command.help or ""):
        yield path
    # Typer's groups are not click's own class.
    for name, child in getattr(command, "commands", {}).items():
        yield from _commands_with_an_example(child, (*path, name))


@pytest.mark.parametrize("command", list(_commands_with_an_example(app_module.app)), ids=" ".join)
def test_each_printed_example_is_one_whole_command(monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]) -> None:
    examples = printed_examples(monkeypatch, *command)
    assert examples
    assert all(examples)
