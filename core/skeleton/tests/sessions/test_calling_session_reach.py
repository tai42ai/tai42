"""A child a session's turn makes stays within the calling session's reach: the compare and its texts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.sessions import AgentTemplate
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.session_ask import session_asker
from tai42_skeleton.sessions import calling_session_reach, tool_reach

from .._fakes.calling_session import CALLER_AGENT, CallingTemplate, CallingTurn, stub_calling_template

#: The registered tools; ``admin_only`` is one the bound identity may not call.
_REGISTERED = ["files_read", "files_write", "notes", "admin_only"]
_DENIED = {"admin_only"}


@pytest.fixture
def calling(monkeypatch: pytest.MonkeyPatch) -> CallingTemplate:
    """The calling session's template at its record's version 3; the gate denies ``admin_only``."""

    async def reach(tools: Any) -> list[str]:
        return [name for name in tool_reach.selected_names(tools, _REGISTERED) if name not in _DENIED]

    monkeypatch.setattr(calling_session_reach, "bound_tool_reach", reach)
    return stub_calling_template(monkeypatch, ["files_*", "notes"], version=3)


def _template(tools: Any) -> AgentTemplate:
    return AgentTemplate(name="child", version=1, kind="neutral", instructions="i", tools=tools)


@pytest.mark.parametrize("tools", [["notes"], ["files_read", "notes"], ["files_w*"], ["admin_only", "notes"], []])
async def test_a_child_within_the_calling_session_s_reach_is_admitted(calling: CallingTemplate, tools: Any) -> None:
    with session_asker(CallingTurn()):
        assert await calling_session_reach.tools_refusal(tools) is None
        assert await calling_session_reach.template_refusal(_template(tools)) is None
    assert calling.reads[0] == (CALLER_AGENT, 3)


async def test_a_name_outside_the_calling_session_s_reach_is_refused_with_its_texts(calling: CallingTemplate) -> None:
    calling.tools = ["notes"]
    with session_asker(CallingTurn()):
        assert (
            await calling_session_reach.tools_refusal(["notes", "files_read"])
            == "tool files_read is not in the calling session's reach"
        )
        assert await calling_session_reach.template_refusal(_template(["files_*"])) == (
            "agent child reaches tool files_read, which is not in the calling session's reach"
        )


async def test_all_readable_under_a_listed_reach_is_refused_with_its_texts(calling: CallingTemplate) -> None:
    with session_asker(CallingTurn()):
        assert (
            await calling_session_reach.tools_refusal("all-readable")
            == "all-readable is wider than the calling session's reach"
        )
        assert await calling_session_reach.template_refusal(_template("all-readable")) == (
            "agent child reaches all-readable, wider than the calling session's reach"
        )


async def test_all_readable_under_all_readable_is_admitted(calling: CallingTemplate) -> None:
    calling.tools = "all-readable"
    with session_asker(CallingTurn()):
        assert await calling_session_reach.tools_refusal("all-readable") is None
        assert await calling_session_reach.template_refusal(_template(["files_read"])) is None


async def test_a_child_naming_no_tools_is_read_as_the_deployment_default(
    calling: CallingTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    calling.tools = ["notes"]
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["files_read"]')
    reset_all_settings()
    with session_asker(CallingTurn()):
        assert (
            await calling_session_reach.tools_refusal(None) == "tool files_read is not in the calling session's reach"
        )


async def test_a_nested_dispatch_of_the_turn_is_checked_as_the_turn(calling: CallingTemplate) -> None:
    calling.tools = ["notes"]
    with session_asker(CallingTurn()):
        nested = asyncio.create_task(calling_session_reach.tools_refusal(["files_read"]))
    assert await nested == "tool files_read is not in the calling session's reach"


async def test_a_run_that_is_no_session_is_not_checked(calling: CallingTemplate) -> None:
    assert await calling_session_reach.tools_refusal("all-readable") is None
    assert await calling_session_reach.template_refusal(_template(["admin_only", "files_read"])) is None
    assert calling.reads == []
