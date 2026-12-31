"""Output rendering: JSON vs table, and control-character stripping.

The renderer treats every server string as untrusted — control characters
(which start terminal escape sequences) must never reach the terminal.
"""

from __future__ import annotations

import io
import json

import pytest

from tai42_cli import render


def test_strip_control_removes_escape_and_control_chars() -> None:
    dirty = "a\x1b[31mred\x1b[0m\x07\x00b"
    cleaned = render.strip_control(dirty)

    assert "\x1b" not in cleaned  # the ESC that arms an ANSI sequence is gone
    assert "\x07" not in cleaned  # BEL
    assert "\x00" not in cleaned  # NUL
    # The inert printable remainder survives; only the control bytes were dropped.
    assert cleaned == "a[31mred[0mb"


def test_strip_control_keeps_line_breaks_and_tabs() -> None:
    assert render.strip_control("a\n\tb\r\x1b\u200bc") == "a\n\tbc"


# A bell, a C1 character and a zero-width space: none is part of an ANSI sequence the stream itself would drop.
_DIRTY = "one\x07\n\ttwo\x9b\u200b\r é"
_CLEAN = "one\n\ttwo é"


@pytest.mark.parametrize(("nl", "end"), [(True, "\n"), (False, "")])
@pytest.mark.parametrize("err", [False, True])
def test_write_text_strips_what_it_writes_to_either_stream(
    capsys: pytest.CaptureFixture[str], err: bool, nl: bool, end: str
) -> None:
    render.write_text(_DIRTY, err=err, nl=nl)

    written = f"{_CLEAN}{end}"
    assert tuple(capsys.readouterr()) == (("", written) if err else (written, ""))


def test_write_text_writes_to_the_file_it_is_given(capsys: pytest.CaptureFixture[str]) -> None:
    file = io.StringIO()
    render.write_text(_DIRTY, file=file)

    assert file.getvalue() == f"{_CLEAN}\n"
    assert tuple(capsys.readouterr()) == ("", "")


def test_one_line_reads_each_whitespace_run_as_one_space() -> None:
    assert render.one_line("a\n\tb  c") == "a b c"


def test_render_json_is_parseable_and_escapes_controls() -> None:
    payload = {"name": "tool\x1bx", "items": [1, 2]}
    text = render.render_json(payload)

    parsed = json.loads(text)
    assert parsed == payload
    # A raw ESC never appears in the JSON text — json.dumps escapes it.
    assert "\x1b" not in text


def test_render_table_aligns_columns_and_strips_controls() -> None:
    records = [{"name": "alpha\x1b", "count": 3}, {"name": "b", "count": 12}]
    table = render.render_table(records, ["name", "count"])

    lines = table.splitlines()
    assert lines[0].split() == ["name", "count"]
    assert set(lines[1]) <= {"-", " "}  # separator row
    assert "\x1b" not in table
    assert "alpha" in lines[2]
    assert "12" in lines[3]


def test_render_table_ends_each_line_where_its_text_ends() -> None:
    long = "x" * 5000
    records = [
        {"id": "a", "kind": "short", "value": 1},
        {"id": "b", "kind": "a longer kind", "value": long},
        {"id": "c", "kind": "", "value": None},
    ]

    assert render.render_table(records, ["id", "kind", "value"]).split("\n") == [
        "id  kind           value",
        "--  -------------  -----",
        "a   short          1",
        f"b   a longer kind  {long}",
        "c",
    ]


def test_render_table_lets_a_cell_longer_than_a_terminal_line_run_past_its_column() -> None:
    records = [
        {"id": "a", "kind": "f" * 80, "value": 1},
        {"id": "b", "kind": "p" * 81, "value": 2},
        {"id": "c", "kind": "k", "value": 3},
    ]

    assert render.render_table(records, ["id", "kind", "value"]).split("\n") == [
        f"id  {'kind'.ljust(80)}  value",
        f"--  {'-' * 80}  -----",
        f"a   {'f' * 80}  1",
        f"b   {'p' * 81}  2",
        f"c   {'k'.ljust(80)}  3",
    ]


def test_render_table_keeps_words_apart_across_line_breaks() -> None:
    records = [{"name": "echo", "description": "Return it unchanged, the default subject for extension\n\tattachment."}]
    table = render.render_table(records, ["name", "description"])

    # A cell stays on one table line: each whitespace run, line breaks and tabs included,
    # reads as one space, so the words on either side of a break stay apart.
    lines = table.splitlines()
    assert len(lines) == 3
    assert "subject for extension attachment." in lines[2]


def test_print_records_json_output_emits_json_list(capsys: pytest.CaptureFixture[str]) -> None:
    records = [{"name": "a"}, {"name": "b"}]
    render.print_records(records, ["name"], json_output=True)

    out = capsys.readouterr().out
    assert json.loads(out) == records


def test_print_json_writes_the_json_exact_to_the_file_it_is_given(capsys: pytest.CaptureFixture[str]) -> None:
    file = io.StringIO()
    data = {"name": _DIRTY}
    render.print_json(data, file=file)

    assert file.getvalue() == f"{render.render_json(data)}\n"
    assert "\x9b\u200b" in file.getvalue()
    assert tuple(capsys.readouterr()) == ("", "")


def test_print_records_table_output_emits_table(capsys: pytest.CaptureFixture[str]) -> None:
    render.print_records([{"name": "a"}], ["name"], json_output=False)

    out = capsys.readouterr().out
    assert "name" in out
    assert "a" in out
    # Not JSON — a bare table has no surrounding brackets.
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)


def test_print_result_mapping_renders_key_value_table(capsys: pytest.CaptureFixture[str]) -> None:
    render.print_result({"mode": "file", "ready": True}, json_output=False)

    out = capsys.readouterr().out
    assert "field" in out
    assert "value" in out
    assert "mode" in out
    assert "file" in out


def test_print_result_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    render.print_result({"mode": "file"}, json_output=True)

    assert json.loads(capsys.readouterr().out) == {"mode": "file"}


def test_print_result_writes_a_text_with_its_line_breaks_and_indentation(capsys: pytest.CaptureFixture[str]) -> None:
    render.print_result("# Title\n\n- one\n    two\x1b[31m\n\tthree", json_output=False)

    assert capsys.readouterr().out == "# Title\n\n- one\n    two[31m\n\tthree\n"
