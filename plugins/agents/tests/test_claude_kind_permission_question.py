"""The text of a permission question: the call as a record of it holds it, and why it is asked about."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.secrets import SECRET_MARK

from tai42_agents.claude_code.engine.protocol import ToolPermission
from tai42_agents.claude_code.kind.permission_question import permission_question

from .conftest import APP

STORE = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "key": {"type": "string", **SECRET_MARK},
        "env": {"type": "object", "additionalProperties": {"type": "string", **SECRET_MARK}},
    },
}
NOTE = {"type": "object", "properties": {"key": {"type": "string"}}}


@pytest.fixture(autouse=True)
def _held_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(APP.tools.held, "srv__db.store", STORE)
    monkeypatch.setitem(APP.tools.held, "note", NOTE)


def question(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    platform_tool: str | None = None,
    reason: str | None = None,
    blocked_path: str | None = None,
) -> str:
    asked = ToolPermission(
        tool_name=tool_name,
        platform_tool=platform_tool,
        tool_input=tool_input,
        reason=reason,
        blocked_path=blocked_path,
    )
    return asyncio.run(permission_question(asked))


def test_an_argument_the_tools_schema_marks_a_secret_shows_as_the_placeholder() -> None:
    tool_input = {"name": "h\u00e9", "key": "k-1", "env": {"A": "k-2"}}
    assert question("mcp__tai42__srv__db_store", tool_input, platform_tool="srv__db.store") == (
        'mcp__tai42__srv__db_store\n{\n  "name": "h\u00e9",\n  "key": "[secret]",\n'
        '  "env": {\n    "A": "[secret]"\n  }\n}'
    )
    assert tool_input == {"name": "h\u00e9", "key": "k-1", "env": {"A": "k-2"}}


@pytest.mark.parametrize(
    ("tool_name", "platform_tool"),
    [("mcp__tai42__note", "note"), ("mcp__tai42__gone", "gone"), ("mcp__other__note", None), ("Bash", None)],
)
def test_a_tool_that_marks_none_or_is_none_of_the_platforms_shows_its_input_as_given(
    tool_name: str, platform_tool: str | None
) -> None:
    assert (
        question(tool_name, {"key": "h\u00e9"}, platform_tool=platform_tool)
        == f'{tool_name}\n{{\n  "key": "h\u00e9"\n}}'
    )


def test_the_question_names_the_reason_and_the_blocked_path() -> None:
    assert question("Read", {}, reason="a hook asked", blocked_path="/etc/x") == (
        "Read\n{}\nReason: a hook asked\nBlocked path: /etc/x"
    )
