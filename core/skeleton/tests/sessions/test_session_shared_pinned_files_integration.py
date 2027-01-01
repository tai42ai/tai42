"""A shared agent's pinned files read as its owner's at every build, on a REAL Postgres and Redis.

The agent and the stored file its skill pins are its owner's, the file private; the session is a sharee's. The open,
the move, the fork and the wake each run a build that reads the file by the app's own read of a stored file. What
else the build reads is the sharee's: a file of their own, and none of the owner's the version does not pin.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.app import tai42_app
from tai42_contract.sessions import AgentTemplate, AgentTemplateBody, AgentTemplateOwnership, StoredFolder
from tai42_kit.time_testing import poll_until

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.sessions import fork_session, move_session_version, open_session
from tai42_skeleton.sessions.actor import turn_binds
from tai42_skeleton.sessions.template_store import agent_template_store

from .._fakes.caller_identity import caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

OWNER = "p-owner"
SHAREE = "p-sharee"
PINNED = "skills/notes/SKILL.md"
OWNER_S_OTHER = "docs/private.md"
SHAREE_S_OWN = "docs/own.md"


@pytest.fixture(autouse=True)
def as_the_sharee(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The stored files staged with the ownership rule on, every act and every session's identity the sharee's."""

    async def person(principal_id: str) -> Person:
        return Person(key=principal_id, principal_ids=(principal_id,))

    async def rebuilt(key: str, *, door: str) -> CallerIdentity:
        return caller_identity(key)

    monkeypatch.setattr("tai42_skeleton.operations.limits.effective.person_of_principal", person)
    monkeypatch.setattr(turn_binds, "rebuild_door_identity", rebuilt)
    records = stage_gated_stored_files(monkeypatch)
    stage_stored_file(records, PINNED, "the owner's skill", owner=OWNER)
    stage_stored_file(records, OWNER_S_OTHER, "the owner's own", owner=OWNER)
    stage_stored_file(records, SHAREE_S_OWN, "the sharee's own", owner=SHAREE)
    with execution_identity_scope(caller_identity(SHAREE)):
        yield


def _body(world: SessionWorld, *, skilled: bool) -> AgentTemplateBody:
    skills = [StoredFolder(name="notes", source="skills/notes", files=[PINNED])] if skilled else []
    return AgentTemplateBody(kind=world.kind.name, instructions="be brief", skills=skills)


async def _shared_agent(world: SessionWorld, *, skilled: bool) -> str:
    name = f"shared-{uuid.uuid4().hex[:8]}"
    world.naming_agents.append(name)
    ownership = AgentTemplateOwnership(owner=OWNER, visibility="shared", shared_with=[SHAREE])
    await agent_template_store().create(name, _body(world, skilled=skilled), ownership)
    return name


def _builds_write_stored_files(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, *others: str) -> None:
    """Make each later build write the files its version pins, then ``others``, each read as a kind reads one."""
    build = world.kind.build

    async def writing(rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        pinned = [file_id for skill in template.skills for file_id in skill.files or []]
        for file_id in [*pinned, *others]:
            data, _ = await tai42_app.storage.resource_manager.load_stored(file_id, with_mime=False)
            await rt.sandbox.put_file(file_id, data)
        await build(rt, template, previous)

    monkeypatch.setattr(world.kind, "build", writing)


async def _settled(world: SessionWorld, session_id: str, event: str, *, failures_before: int = 0) -> list[object]:
    """Wait for ``event`` or a failure past the first ``failures_before``; the data of each failure past them."""

    async def settled() -> bool:
        names = await world.event_names(session_id)
        return event in names or names.count("session.failed") > failures_before

    await poll_until(settled)
    failures = await world.events_named(session_id, "session.failed")
    return [failed.data for failed in failures[failures_before:]]


async def _open(world: SessionWorld, agent: str) -> str:
    session_id = str((await open_session(agent=agent))["id"])
    assert await _settled(world, session_id, "session.opened") == []
    return session_id


async def test_a_sharee_s_open_writes_the_files_the_agent_pins(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _builds_write_stored_files(world, monkeypatch)
    session_id = await _open(world, await _shared_agent(world, skilled=True))
    assert world.sandbox.workspace_files(session_id)[PINNED] == b"the owner's skill"


async def test_a_sharee_s_move_writes_the_files_the_new_version_pins(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _builds_write_stored_files(world, monkeypatch)
    agent = await _shared_agent(world, skilled=False)
    session_id = await _open(world, agent)
    await agent_template_store().save_version(agent, _body(world, skilled=True))
    await move_session_version(session_id, 2)
    assert await _settled(world, session_id, "session.agent_version") == []
    assert world.sandbox.workspace_files(session_id)[PINNED] == b"the owner's skill"


async def test_a_sharee_s_fork_writes_the_files_the_agent_pins(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _open(world, await _shared_agent(world, skilled=True))
    _builds_write_stored_files(world, monkeypatch)
    forked = str((await fork_session(source))["id"])
    assert await _settled(world, forked, "session.opened") == []
    assert world.sandbox.workspace_files(forked)[PINNED] == b"the owner's skill"


async def test_a_sharee_s_wake_writes_the_files_the_agent_pins(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.kind.build_raises = "no disk"
    session_id = str((await open_session(agent=await _shared_agent(world, skilled=True)))["id"])
    await world.until_event(session_id, "session.failed")
    world.kind.build_raises = None
    _builds_write_stored_files(world, monkeypatch)
    await world.send(session_id, "hi")
    assert await _settled(world, session_id, "turn.ended", failures_before=1) == []
    assert world.sandbox.workspace_files(session_id)[PINNED] == b"the owner's skill"


async def test_a_build_reads_the_sharee_s_own_file_beside_the_pinned_one(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _builds_write_stored_files(world, monkeypatch, SHAREE_S_OWN)
    session_id = await _open(world, await _shared_agent(world, skilled=True))
    assert world.sandbox.workspace_files(session_id)[SHAREE_S_OWN] == b"the sharee's own"


async def test_a_build_reads_no_file_of_the_owner_s_the_version_does_not_pin(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _builds_write_stored_files(world, monkeypatch, OWNER_S_OTHER)
    session_id = str((await open_session(agent=await _shared_agent(world, skilled=True)))["id"])
    failures = await _settled(world, session_id, "session.opened")
    assert failures == [{"code": "open_failed", "message": OWNER_S_OTHER}]
    assert OWNER_S_OTHER not in world.sandbox.workspace_files(session_id)
