"""A child a session's turn makes stays within the calling session's reach: the compare and its texts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplate, AgentTemplateOwnership
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.sessions import calling_session_reach, template_reach, tool_reach
from tai42_skeleton.tools.held_names import HeldNames
from tai42_skeleton.tools.stage_frames import record_frame

from .._fakes.calling_session import CALLER_AGENT, CallingTemplate, CallingTurn, stub_calling_template
from .._fakes.ownership_check import set_ownership_gate

#: The registered tools; ``hers`` is the templates' owner's, which the bound identity may not use of its own right.
_REGISTERED = ["files_read", "files_write", "notes", "hers"]

pytestmark = pytest.mark.usefixtures("bound_app")


@pytest.fixture
def calling(monkeypatch: pytest.MonkeyPatch) -> CallingTemplate:
    """The calling session's template at its record's version 3; every template is ``alice``'s, as ``hers`` is."""

    class _Tools:
        async def get_tools(self) -> dict[str, object]:
            return dict.fromkeys(_REGISTERED, SimpleNamespace(meta=None))

    async def admitted(app: object, names: Iterable[str], held: HeldNames | None) -> set[str]:
        held = HeldNames.in_flight() if held is None else held
        return {name for name in names if name != "hers" or await held.owner_holding(name) == "alice"}

    async def owned(_name: str) -> AgentTemplateOwnership:
        return AgentTemplateOwnership(owner="alice", visibility="shared", shared_with="*")

    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(tool_reach, "tai42_app", SimpleNamespace(tools=_Tools()))
    monkeypatch.setattr(tool_reach, "tools_in_reach", admitted)
    monkeypatch.setattr(template_reach, "stored_template_ownership", owned)
    return stub_calling_template(monkeypatch, ["files_*", "notes"], version=3)


def _template(tools: Any) -> AgentTemplate:
    return AgentTemplate(name="child", version=1, kind="neutral", instructions="i", tools=tools)


@pytest.mark.parametrize("tools", [["notes"], ["files_read", "notes"], ["files_w*"], ["h*", "notes"], []])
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


@pytest.mark.parametrize("calling_tools", [["notes"], ["h*", "notes"], "all-readable"])
async def test_a_child_s_named_tool_is_its_owner_s_and_outside_a_calling_session_that_does_not_name_it(
    calling: CallingTemplate, calling_tools: Any
) -> None:
    calling.tools = calling_tools
    with session_asker(CallingTurn()):
        assert await calling_session_reach.template_refusal(_template(["hers"])) == (
            "agent child reaches tool hers, which is not in the calling session's reach"
        )


async def test_a_child_naming_a_tool_the_calling_session_s_template_names_is_admitted(
    calling: CallingTemplate,
) -> None:
    calling.tools = ["hers"]
    with session_asker(CallingTurn()):
        assert await calling_session_reach.template_refusal(_template(["hers"])) is None


async def test_a_tool_a_template_being_written_names_is_read_with_the_writer_s_own_right(
    calling: CallingTemplate,
) -> None:
    calling.tools = ["hers"]
    with session_asker(CallingTurn()), record_frame(AGENT_TEMPLATE_KIND, "another"):
        assert await calling_session_reach.tools_refusal(["hers"]) is None
    calling.tools = ["notes"]
    with session_asker(CallingTurn()), record_frame(AGENT_TEMPLATE_KIND, "another"):
        assert await calling_session_reach.tools_refusal(["hers"]) is None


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
    assert await calling_session_reach.template_refusal(_template(["hers", "files_read"])) is None
    assert calling.reads == []
