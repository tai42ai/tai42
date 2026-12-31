"""Harness self-test for reading what a ``tai`` command printed: tables, a payload, a refusal, a question refused."""

from __future__ import annotations

import subprocess

import pytest
from tai42_cli.render import render_table

from tai42_e2e.tai_cli import cli_declined, cli_json, cli_refusal, cli_text, table_fields, table_rows

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]


def _ran(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["tai"], code, stdout, stderr)


def test_a_table_s_rows_are_read_back_by_column_in_the_header_s_order() -> None:
    records = [{"name": "two words", "tags": ["a", "b"], "owner": None}, {"name": "x", "tags": [], "owner": "o"}]
    rows = table_rows(render_table(records, ["owner", "name", "tags"]) + "\n")
    assert list(rows[0]) == ["owner", "name", "tags"]
    assert rows == [
        {"owner": "", "name": "two words", "tags": '["a", "b"]'},
        {"owner": "o", "name": "x", "tags": "[]"},
    ]
    assert table_rows(render_table([], ["name"])) == []


def test_a_field_table_is_read_back_by_field() -> None:
    printed = render_table(
        [{"field": "limit", "value": "0 of 5"}, {"field": "note", "value": None}], ["field", "value"]
    )
    assert table_fields(printed) == {"limit": "0 of 5", "note": ""}


def test_a_payload_is_read_of_a_clean_exit_alone() -> None:
    assert cli_json(_ran(0, '{"a": 1}')) == {"a": 1}
    with pytest.raises(AssertionError, match=r"exit 1; stderr:\s+refused"):
        cli_text(_ran(1, "", "refused"))


def test_a_refusal_s_text_is_read_of_its_own_status_alone() -> None:
    refused = _ran(1, "", "Error (HTTP 409): a turn is running\n")
    assert cli_refusal(refused, 409) == "a turn is running"
    for other, status in ((refused, 404), (_ran(0), 409), (_ran(1, "printed", refused.stderr), 409)):
        with pytest.raises(AssertionError):
            cli_refusal(other, status)


def test_a_question_answered_no_is_read_of_an_exit_1_that_printed_no_data() -> None:
    asked = "Save it? [y/N]:Aborted.\n"
    assert cli_declined(_ran(1, " ", asked)) == asked
    for other in (_ran(0, " ", asked), _ran(1, " saved\n", asked)):
        with pytest.raises(AssertionError):
            cli_declined(other)
