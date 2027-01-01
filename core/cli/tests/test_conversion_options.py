"""The ``--convert`` option, on a command of its own."""

from __future__ import annotations

import json

import pytest
import typer
from typer.testing import CliRunner

from tai42_cli.commands._conversion_options import ConvertOption, conversion_lines
from tai42_cli.render import print_json

from .remote_harness import visible

_app = typer.Typer()


@_app.command()
def _print_lines(convert: ConvertOption = None) -> None:
    print_json(conversion_lines(convert))


def test_each_convert_is_one_line_in_the_order_given() -> None:
    result = CliRunner().invoke(_app, ["--convert", "application/pdf:text/plain", "--convert", "text/csv:image/png"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {"from_format": "application/pdf", "to_format": "text/plain"},
        {"from_format": "text/csv", "to_format": "image/png"},
    ]


def test_no_convert_is_no_line() -> None:
    result = CliRunner().invoke(_app, [])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


@pytest.mark.parametrize("value", ["application/pdf", ":text/plain", "application/pdf:", "a/b:c/d:e/f", ""])
def test_a_value_of_another_shape_is_a_usage_error(value: str) -> None:
    result = CliRunner().invoke(_app, ["--convert", value])
    assert result.exit_code == 2
    assert f"expected FROM:TO, got {value!r}" in visible(result.output)


def test_the_help_says_the_form_and_that_it_repeats() -> None:
    result = CliRunner().invoke(_app, ["--help"])
    assert result.exit_code == 0, result.output
    assert (
        "Convert the files of a format before they are handed on, as FROM:TO, "
        "e.g. application/pdf:text/plain (repeatable)."
    ) in visible(result.output)
