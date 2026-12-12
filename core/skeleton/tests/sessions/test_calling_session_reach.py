"""A child a session's turn makes stays within the calling session's reach: the compare and its texts."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import AgentTemplate
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.session_ask import session_asker
from tai42_skeleton.sessions import calling_session_reach, tool_reach

#: The registered tools; ``admin_only`` is one the bound identity may not call.
_REGISTERED = ["files_read", "files_write", "notes", "admin_only"]
_DENIED = {"admin_only"}


class _Turn:
    """The asker a session's turn deposits: the calling session ``caller``."""

    session_id = "caller"
    owner = "alice"

    async def ask(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("the compare asks nothing")


@pytest.fixture
def calling(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The calling session's ``tools`` (``calling["tools"]``) at its record's version; the gate denies
    ``admin_only``."""
    state: dict[str, Any] = {"tools": ["files_*", "notes"], "reads": []}

    async def read_record(session_id: str) -> Any:
        return SimpleNamespace(agent="caller-agent", agent_version=3)

    async def template_at(name: str, version: int) -> Any:
        state["reads"].append((name, version))
        return SimpleNamespace(tools=state["tools"])

    async def reach(tools: Any) -> list[str]:
        return [name for name in tool_reach.selected_names(tools, _REGISTERED) if name not in _DENIED]

    monkeypatch.setattr(calling_session_reach, "read_record", read_record)
    monkeypatch.setattr(calling_session_reach, "template_at", template_at)
    monkeypatch.setattr(calling_session_reach, "bound_tool_reach", reach)
    return state


def _template(tools: Any) -> AgentTemplate:
    return AgentTemplate(name="child", version=1, kind="neutral", instructions="i", tools=tools)


@pytest.mark.parametrize("tools", [["notes"], ["files_read", "notes"], ["files_w*"], ["admin_only", "notes"], []])
async def test_a_child_within_the_calling_session_s_reach_is_admitted(calling: dict[str, Any], tools: Any) -> None:
    with session_asker(_Turn()):
        assert await calling_session_reach.tools_refusal(tools) is None
        assert await calling_session_reach.template_refusal(_template(tools)) is None
    assert calling["reads"][0] == ("caller-agent", 3)


async def test_a_name_outside_the_calling_session_s_reach_is_refused_with_its_texts(calling: dict[str, Any]) -> None:
    calling["tools"] = ["notes"]
    with session_asker(_Turn()):
        assert (
            await calling_session_reach.tools_refusal(["notes", "files_read"])
            == "tool files_read is not in the calling session's reach"
        )
        assert await calling_session_reach.template_refusal(_template(["files_*"])) == (
            "agent child reaches tool files_read, which is not in the calling session's reach"
        )


async def test_all_readable_under_a_listed_reach_is_refused_with_its_texts(calling: dict[str, Any]) -> None:
    with session_asker(_Turn()):
        assert (
            await calling_session_reach.tools_refusal("all-readable")
            == "all-readable is wider than the calling session's reach"
        )
        assert await calling_session_reach.template_refusal(_template("all-readable")) == (
            "agent child reaches all-readable, wider than the calling session's reach"
        )


async def test_all_readable_under_all_readable_is_admitted(calling: dict[str, Any]) -> None:
    calling["tools"] = "all-readable"
    with session_asker(_Turn()):
        assert await calling_session_reach.tools_refusal("all-readable") is None
        assert await calling_session_reach.template_refusal(_template(["files_read"])) is None


async def test_a_child_naming_no_tools_is_read_as_the_deployment_default(
    calling: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calling["tools"] = ["notes"]
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["files_read"]')
    reset_all_settings()
    with session_asker(_Turn()):
        assert (
            await calling_session_reach.tools_refusal(None) == "tool files_read is not in the calling session's reach"
        )


async def test_a_nested_dispatch_of_the_turn_is_checked_as_the_turn(calling: dict[str, Any]) -> None:
    calling["tools"] = ["notes"]
    with session_asker(_Turn()):
        nested = asyncio.create_task(calling_session_reach.tools_refusal(["files_read"]))
    assert await nested == "tool files_read is not in the calling session's reach"


async def test_a_run_that_is_no_session_is_not_checked(calling: dict[str, Any]) -> None:
    assert await calling_session_reach.tools_refusal("all-readable") is None
    assert await calling_session_reach.template_refusal(_template(["admin_only", "files_read"])) is None
    assert calling["reads"] == []
