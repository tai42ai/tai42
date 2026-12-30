"""How Claude Code spells the name of a platform tool."""

from __future__ import annotations

import pytest

from tai42_agents.claude_code.engine.bridge_names import engine_tool_name


@pytest.mark.parametrize(
    ("name", "spelled"),
    [
        ("Send-event_1", "Send-event_1"),
        ("srv__db.create", "srv__db_create"),
        ("a..b", "a__b"),
        ("a/b c:d@e", "a_b_c_d_e"),
        ("a\u00e9b", "a_b"),
        ("a\U0001f600b", "a__b"),
        ("x" * 63 + ".", "x" * 63 + "_"),
    ],
)
def test_each_character_but_a_letter_a_digit_a_dash_and_an_underscore_reads_as_an_underscore(
    name: str, spelled: str
) -> None:
    assert engine_tool_name(name) == f"mcp__tai42__{spelled}"
