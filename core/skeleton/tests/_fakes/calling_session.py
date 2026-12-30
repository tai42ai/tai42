"""A session's turn as the calling-session reach check meets it: the asker the turn deposits, and the calling
session's record and template the check reads."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import AgentTemplate, AgentTemplateOwnership

from tai42_skeleton.sessions import calling_session_reach, tool_reach
from tai42_skeleton.sessions.template_reach import named_tools
from tai42_skeleton.tools.held_names import HoldingRecord, with_origins

#: The id of the calling session a stubbed turn acts for.
CALLER = "caller"

#: The template the calling session's record names.
CALLER_AGENT = "caller-agent"


class CallingTurn:
    """The asker a session's turn deposits for the calling session ``session_id``, owned by ``owner``."""

    def __init__(self, session_id: str = CALLER, owner: str = "alice") -> None:
        self.session_id = session_id
        self.owner = owner

    async def answered_conversation(self) -> None:
        return None

    async def ask(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("a session's turn acting on a child asks nothing")


@dataclass
class CallingTemplate:
    """The calling session's template ``tools``, its ``owner``, and each ``(name, version)`` the check read it at."""

    tools: Any
    owner: str = "alice"
    reads: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])


def stub_calling_template(monkeypatch: pytest.MonkeyPatch, tools: Any, *, version: int) -> CallingTemplate:
    """Serve the reach check :data:`CALLER`'s record at ``version`` of :data:`CALLER_AGENT`, whose ``tools`` are
    the returned template's ``tools`` as they stand at each read."""
    calling = CallingTemplate(tools)

    async def read_record(session_id: str) -> Any:
        assert session_id == CALLER
        return SimpleNamespace(agent=CALLER_AGENT, agent_version=version)

    async def template_at(name: str, at: int) -> AgentTemplate:
        calling.reads.append((name, at))
        return AgentTemplate(name=name, version=at, kind="neutral", instructions="i", tools=calling.tools)

    stored_holding = tool_reach.template_holding

    async def template_holding(template: AgentTemplate) -> HoldingRecord:
        if template.name != CALLER_AGENT:
            return await stored_holding(template)
        ownership = AgentTemplateOwnership(owner=calling.owner)
        return HoldingRecord(ownership, with_origins(named_tools(template.tools)))

    monkeypatch.setattr(tool_reach, "template_holding", template_holding)
    monkeypatch.setattr(calling_session_reach, "read_record", read_record)
    monkeypatch.setattr(calling_session_reach, "template_at", template_at)
    return calling
