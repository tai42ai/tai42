"""The version an open names: one the agent does not have is not found, and the reason names both."""

from __future__ import annotations

import pytest
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership

from tai42_skeleton.db import locks as db_locks
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.sessions import open_session
from tai42_skeleton.sessions.template_store import agent_template_store

from ..._fakes.advisory_locks import FakeAdvisoryLocks
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import set_ownership_gate


@pytest.mark.usefixtures("versioning_pg")
async def test_an_open_at_a_version_the_agent_does_not_have_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(db_locks, "pinned_connection", FakeAdvisoryLocks().pinned_connection)
    body = AgentTemplateBody(kind="neutral", instructions="be brief")
    await agent_template_store().create("assistant", body, AgentTemplateOwnership(owner="alice"))
    with (
        bound_caller_identity("alice"),
        pytest.raises(NotFoundError, match=r"^agent assistant has no version 9$"),
    ):
        await open_session(agent="assistant", agent_version=9)
