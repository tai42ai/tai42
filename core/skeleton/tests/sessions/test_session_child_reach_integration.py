"""A session's turn opens, forks and moves a session only within its own reach, on a REAL Postgres and Redis.

The open reads the version it opens, the fork the source session's template at its ``agent_version``, the move the
version moved to; a run that is no session is not checked.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership, TemplateTools
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until
from tests._store_sql import execute_store_sql

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.interactions.session_ask import session_asker
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import close_session, fork_session, move_session_version, open_session
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store

from .._fakes.calling_session import CallingTurn
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_TOOLS = ("child_reach_a", "child_reach_b", "child_reach_c")


class _Sessions:
    """The world's acts on templates of its own and the sessions they open, each closed and deleted at the end."""

    def __init__(self, world: SessionWorld) -> None:
        self.world = world
        self.opened: list[str] = []

    async def template(self, *versions: TemplateTools) -> str:
        """A template whose versions carry ``versions``' tools in order; its name."""
        name = f"child-{uuid.uuid4().hex[:8]}"
        store = agent_template_store()
        first, *rest = versions
        await store.create(
            name,
            self._body(first),
            AgentTemplateOwnership(owner=DEPLOYMENT_IDENTITY.principal or "deployment"),
        )
        for tools in rest:
            await store.save_version(name, self._body(tools))
        return name

    def _body(self, tools: TemplateTools) -> AgentTemplateBody:
        return AgentTemplateBody(kind=self.world.kind.name, instructions="be brief", tools=tools)

    async def open(self, agent: str, **body: Any) -> str:
        view = await open_session(agent=agent, **body)
        self.opened.append(str(view["id"]))
        await self.world.until_event(str(view["id"]), "session.opened")
        return str(view["id"])

    async def fork(self, session_id: str) -> str:
        view = await fork_session(session_id)
        self.opened.append(str(view["id"]))
        await self.world.until_event(str(view["id"]), "session.opened")
        return str(view["id"])

    async def caller(self, tools: TemplateTools) -> str:
        return await self.open(await self.template(tools))


@pytest.fixture
async def sessions(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Sessions]:
    """The probe tools registered, the open-sessions limit room for the acts, and every session opened closed and its
    row deleted."""
    monkeypatch.setenv("TAI_SESSIONS_MAX_OPEN_PER_PERSON", "50")
    reset_all_settings()
    for name in _TOOLS:

        async def probe() -> str:
            """A tool a reach selects."""
            return "probe"

        probe.__name__ = name
        tai42_app.tools.tool(force=True)(probe)
    acting = _Sessions(world)
    try:
        yield acting
    finally:
        for session_id in acting.opened:
            await close_session(session_id, force=True)
            await world.until_event(session_id, "session.closed")
        await execute_store_sql("DELETE FROM sessions WHERE id = ANY(%s)", (acting.opened,))
        for name in _TOOLS:
            tai42_app.tools.remove_tool(name)


async def test_a_turn_opens_a_template_within_its_reach_and_is_refused_one_beyond_it(sessions: _Sessions) -> None:
    calling = await sessions.caller(["child_reach_a", "child_reach_b"])
    within = [await sessions.template(tools) for tools in (["child_reach_a"], ["child_reach_b*"], [])]
    beyond_name = await sessions.template(["child_reach_a", "child_reach_c"])
    beyond_all = await sessions.template("all-readable")
    with session_asker(CallingTurn(calling, owner="deployment")):
        for agent in within:
            await sessions.open(agent)
        for agent, refusal in (
            (
                beyond_name,
                f"agent {beyond_name} reaches tool child_reach_c, which is not in the calling session's reach",
            ),
            (beyond_all, f"agent {beyond_all} reaches all-readable, wider than the calling session's reach"),
        ):
            with pytest.raises(BadRequestError) as refused:
                await open_session(agent=agent)
            assert str(refused.value) == refusal


async def test_the_open_reads_the_version_it_opens(sessions: _Sessions) -> None:
    calling = await sessions.caller(["child_reach_a"])
    agent = await sessions.template(["child_reach_a"], ["child_reach_c"])
    with session_asker(CallingTurn(calling, owner="deployment")):
        await sessions.open(agent, agent_version=1)
        with pytest.raises(BadRequestError) as refused:
            await open_session(agent=agent)
    assert (
        str(refused.value) == f"agent {agent} reaches tool child_reach_c, which is not in the calling session's reach"
    )


async def test_all_readable_is_opened_under_an_all_readable_turn(sessions: _Sessions) -> None:
    calling = await sessions.caller("all-readable")
    agent = await sessions.template("all-readable")
    with session_asker(CallingTurn(calling, owner="deployment")):
        await sessions.open(agent)


async def test_the_fork_reads_the_source_session_s_template_at_its_agent_version(sessions: _Sessions) -> None:
    calling = await sessions.caller(["child_reach_a"])
    moved_on = await sessions.template(["child_reach_a"])
    sibling = await sessions.open(moved_on)
    await agent_template_store().save_version(moved_on, sessions._body(["child_reach_c"]))
    beyond = await sessions.template(["child_reach_c"])
    wide_sibling = await sessions.open(beyond)
    with session_asker(CallingTurn(calling, owner="deployment")):
        forked = await sessions.fork(sibling)
        with pytest.raises(BadRequestError) as refused:
            await fork_session(wide_sibling)
    assert (
        str(refused.value) == f"agent {beyond} reaches tool child_reach_c, which is not in the calling session's reach"
    )
    record = await read_record(forked)
    assert record is not None
    assert (record.agent, record.agent_version) == (moved_on, 1)


async def test_the_move_reads_the_version_moved_to(sessions: _Sessions) -> None:
    calling = await sessions.caller(["child_reach_a", "child_reach_b"])
    agent = await sessions.template(["child_reach_a"], "all-readable", ["child_reach_b"])
    sibling = await sessions.open(agent, agent_version=1)
    with session_asker(CallingTurn(calling, owner="deployment")):
        with pytest.raises(BadRequestError) as refused:
            await move_session_version(sibling, version=2)
        assert str(refused.value) == f"agent {agent} reaches all-readable, wider than the calling session's reach"
        await move_session_version(sibling, version=3)

    async def moved() -> bool:
        record = await read_record(sibling)
        return record is not None and record.agent_version == 3

    await poll_until(moved)


async def test_a_run_that_is_no_session_opens_forks_and_moves_unchecked(sessions: _Sessions) -> None:
    agent = await sessions.template(["child_reach_c"], "all-readable")
    sibling = await sessions.open(agent, agent_version=1)
    await sessions.fork(sibling)
    await move_session_version(sibling, version=2)
    await sessions.open(agent)
