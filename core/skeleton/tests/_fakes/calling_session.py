"""A session's turn as the calling-session reach check meets it: the asker the turn deposits, and the calling
session's record and template the check reads."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.sessions import calling_session_reach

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
    """The calling session's template ``tools``, and each ``(name, version)`` the check read it at."""

    tools: Any
    reads: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])


def stub_calling_template(monkeypatch: pytest.MonkeyPatch, tools: Any, *, version: int) -> CallingTemplate:
    """Serve the reach check :data:`CALLER`'s record at ``version`` of :data:`CALLER_AGENT`, whose ``tools`` are
    the returned template's ``tools`` as they stand at each read."""
    calling = CallingTemplate(tools)

    async def read_record(session_id: str) -> Any:
        assert session_id == CALLER
        return SimpleNamespace(agent=CALLER_AGENT, agent_version=version)

    async def template_at(name: str, at: int) -> Any:
        calling.reads.append((name, at))
        return SimpleNamespace(tools=calling.tools)

    monkeypatch.setattr(calling_session_reach, "read_record", read_record)
    monkeypatch.setattr(calling_session_reach, "template_at", template_at)
    return calling
