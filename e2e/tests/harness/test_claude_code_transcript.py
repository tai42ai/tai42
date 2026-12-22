"""The rows of Claude Code's transcript as a case reads them: one per newline, a line separator inside a row, no row
of an empty line or of a last line still being written, and a whole line that is no row refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tai42_e2e.claude_code_transcript import transcript_entries

pytestmark = pytest.mark.needs("no-stack")


def _line(**fields: str) -> bytes:
    """The line as Claude Code writes it: compact, every character past ASCII as it is."""
    return (json.dumps(fields, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def test_it_reads_one_row_per_newline_a_line_separator_inside_a_row_and_none_of_an_empty_line(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.jsonl"
    path.write_bytes(_line(text="one\u2028line") + b"\n" + _line(text="café — 二"))
    assert transcript_entries(path) == [{"text": "one\u2028line"}, {"text": "café — 二"}]


@pytest.mark.parametrize("cut", [b'{"text":"tw', '{"text":"\u00d7'.encode()[:-1]], ids=["ascii", "inside_a_character"])
def test_it_leaves_out_a_last_line_still_being_written(tmp_path: Path, cut: bytes) -> None:
    path = tmp_path / "t.jsonl"
    path.write_bytes(_line(text="one") + cut)
    assert transcript_entries(path) == [{"text": "one"}]


def test_it_refuses_a_whole_line_that_is_no_json(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_bytes(_line(text="one") + b"torn\n")
    with pytest.raises(json.JSONDecodeError):
        transcript_entries(path)
