"""A session's tool reach on a REAL Postgres and Redis: kept on its row, its change a ``tools.changed``."""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.presets import PresetBody, PresetOwnership
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.operations.sessions import open_session
from tai42_skeleton.sessions.template_store import agent_template_store

from .._fakes.ownership_check import account_disabled, every_role_reads_every_feature
from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def test_a_reach_change_is_written_at_the_next_turn_s_start_across_holds(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended")
    assert world.kind.listed == [[]]
    assert "tools.changed" not in await world.event_names(session_id)

    @tai42_app.tools.tool(force=True)
    async def reach_probe_one() -> str:
        """A probe of the session's reach."""
        return "one"

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["reach_probe_*"]')
    reset_all_settings()
    await world.released(session_id)
    try:
        await world.send(session_id, "second")
        await world.until_event(session_id, "turn.ended", count=2)
        (changed,) = await world.until_event(session_id, "tools.changed")
        assert changed.data == {"added": ["reach_probe_one"], "removed": []}
        assert changed.turn == 0
        assert world.kind.listed[-1] == ["reach_probe_one"]
    finally:
        tai42_app.tools.remove_tool("reach_probe_one")
    await world.released(session_id)
    await world.send(session_id, "third")
    await world.until_event(session_id, "turn.ended", count=3)
    changes = await world.until_event(session_id, "tools.changed", count=2)
    assert changes[-1].data == {"added": [], "removed": ["reach_probe_one"]}


async def _stored_preset(name: str, owner: str, *shared_with: str) -> None:
    visibility = "shared" if shared_with else "private"
    ownership = PresetOwnership(owner=owner, visibility=visibility, shared_with=list(shared_with) or None)
    body = PresetBody(base_tool="echo", description="A probe.")
    await instance.app.versioning.store.create(
        "preset", name, body.model_dump(), ownership=ownership.model_dump(mode="json")
    )


async def test_a_shared_agent_takes_its_turns_once_its_owner_s_account_is_disabled(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    probes = {"owner_probe", "lent_probe"}

    @tai42_app.tools.tool(force=True)
    async def owner_probe() -> str:
        """The agent's owner's own."""
        return "own"

    @tai42_app.tools.tool(force=True)
    async def lent_probe() -> str:
        """Shared with the agent's owner."""
        return "lent"

    manager = instance.app.preset_manager
    origin = manager.preset_origin
    monkeypatch.setattr(manager, "preset_origin", lambda name: name if name in probes else origin(name))
    try:
        await _stored_preset("owner_probe", "alice")
        await _stored_preset("lent_probe", "carol", "alice")
        agent = "helper-of-a-disabled-owner"
        await agent_template_store().create(
            agent,
            AgentTemplateBody(kind=world.kind.name, instructions="be brief", tools=sorted(probes)),
            AgentTemplateOwnership(owner="alice", visibility="shared", shared_with="*"),
        )
        world.naming_agents.append(agent)
        session_id = str((await open_session(agent=agent))["id"])
        await world.until_event(session_id, "session.opened")
        every_role_reads_every_feature(monkeypatch)
        await world.send(session_id, "first")
        await world.until_event(session_id, "turn.ended")
        assert world.kind.listed[-1] == ["lent_probe", "owner_probe"]

        account_disabled(monkeypatch, "alice")
        assert (await world.send(session_id, "second"))["turn"] == 2
        await world.until_event(session_id, "turn.ended", count=2)
        assert world.kind.listed[-1] == ["owner_probe"]
        (changed,) = await world.events_named(session_id, "tools.changed")
        assert changed.data == {"added": [], "removed": ["lent_probe"]}
        assert "error" not in await world.event_names(session_id)
    finally:
        for name in probes:
            tai42_app.tools.remove_tool(name)
