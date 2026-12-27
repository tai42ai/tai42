"""When a session's build is due on a REAL Postgres and Redis, and the documents its build is handed.

A build is due while ``built_version`` differs from ``agent_version`` or ``started_builds`` holds a version; each build
appends its version before it writes, and the write that sets ``built_version`` empties the list.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.sessions import AgentTemplate, AgentTemplateBody, SessionRecord

from tai42_skeleton.operations.sessions import fork_session, move_session_version
from tai42_skeleton.sessions.actor import workspace_build
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def _versions(session_id: str) -> tuple[int, int | None, list[int]]:
    record = await read_record(session_id)
    assert record is not None
    return record.agent_version, record.built_version, record.started_builds


def _builds(world: SessionWorld) -> list[str]:
    return [call for call in world.kind.calls if call.startswith("build")]


async def _new_version(world: SessionWorld, instructions: str) -> None:
    await agent_template_store().save_version(
        world.agent, AgentTemplateBody(kind=world.kind.name, instructions=instructions)
    )


async def _moved(world: SessionWorld, session_id: str, version: int, *, moves: int) -> None:
    await move_session_version(session_id, version)
    await world.until_event(session_id, "session.agent_version", count=moves)


async def _failed(world: SessionWorld, session_id: str, act: Any, *, failures: int = 1) -> None:
    """Run ``act`` with the kind's build raising, to the session's ``failures``-th ``session.failed``."""
    world.kind.build_raises = "no disk"
    await act
    await world.until_event(session_id, "session.failed", count=failures)
    world.kind.build_raises = None


async def _v2_failed_part_way(world: SessionWorld) -> str:
    """A session opened on v1 whose move to v2 failed in its build: ``(2, 1, [2])``."""
    session_id = await world.opened()
    await _new_version(world, "v2")
    await world.idle(session_id)
    await _failed(world, session_id, move_session_version(session_id))
    assert await _versions(session_id) == (2, 1, [2])
    return session_id


async def test_the_open_s_build_is_handed_no_document(world: SessionWorld) -> None:
    session_id = await world.opened()
    assert _builds(world) == ["build 1 after []"]
    assert await _versions(session_id) == (1, 1, [])


async def test_an_open_whose_build_failed_builds_at_the_next_wake_handed_the_started_version(
    world: SessionWorld,
) -> None:
    from tai42_skeleton.operations.sessions import open_session

    world.kind.build_raises = "no disk"
    session_id = str((await open_session(agent=world.agent))["id"])
    await world.until_event(session_id, "session.failed")
    world.kind.build_raises = None
    assert await _versions(session_id) == (1, None, [1])
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    assert _builds(world) == ["build 1 after []", "build 1 after [1]"]
    assert await _versions(session_id) == (1, 1, [])


async def test_a_move_s_rebuild_is_handed_the_built_version_s_document(world: SessionWorld) -> None:
    session_id = await world.opened()
    await _new_version(world, "v2")
    await world.idle(session_id)
    await _moved(world, session_id, 2, moves=1)
    assert _builds(world) == ["build 1 after []", "build 2 after [1]"]
    assert await _versions(session_id) == (2, 2, [])


async def test_a_build_failed_part_way_runs_at_the_next_wake_handed_the_built_and_the_failed_documents(
    world: SessionWorld,
) -> None:
    session_id = await _v2_failed_part_way(world)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    assert _builds(world)[-1] == "build 2 after [1, 2]"
    assert await _versions(session_id) == (2, 2, [])


async def test_a_move_to_a_third_version_after_a_failed_build_is_handed_the_built_and_the_failed_documents(
    world: SessionWorld,
) -> None:
    session_id = await _v2_failed_part_way(world)
    await _new_version(world, "v3")
    await _moved(world, session_id, 3, moves=1)
    assert _builds(world)[-1] == "build 3 after [1, 2]"
    assert await _versions(session_id) == (3, 3, [])


async def test_a_move_back_to_the_built_version_after_a_failed_build_builds_and_empties_the_started_builds(
    world: SessionWorld,
) -> None:
    session_id = await _v2_failed_part_way(world)
    await _moved(world, session_id, 1, moves=1)
    assert _builds(world)[-1] == "build 1 after [1, 2]"
    assert await _versions(session_id) == (1, 1, [])
    assert world.sandbox.workspace_files(session_id)["AGENTS.md"] == b"be brief"


async def test_a_move_back_whose_build_fails_too_is_built_at_the_next_wake(world: SessionWorld) -> None:
    session_id = await _v2_failed_part_way(world)
    await _failed(world, session_id, move_session_version(session_id, 1), failures=2)
    assert await _versions(session_id) == (1, 1, [2, 1])
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    assert _builds(world)[-1] == "build 1 after [1, 2, 1]"
    assert await _versions(session_id) == (1, 1, [])


async def test_a_move_refused_before_its_build_wrote_then_back_builds_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await _new_version(world, "v2")
    await world.idle(session_id)

    async def refused(template: AgentTemplate) -> None:
        raise StepFailedError("build_refused", "file notes is not yours or does not exist")

    with monkeypatch.context() as patched:
        patched.setattr(workspace_build, "refuse_unreached_build_sources", refused)
        await move_session_version(session_id)
        (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data["code"] == "build_refused"
    assert await _versions(session_id) == (2, 1, [])
    await _moved(world, session_id, 1, moves=1)
    assert _builds(world) == ["build 1 after []"]
    assert await _versions(session_id) == (1, 1, [])


async def test_a_wake_after_a_completed_build_builds_nothing(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    await world.send(session_id, "again")
    await world.until_event(session_id, "turn.ended", count=2)
    assert _builds(world) == ["build 1 after []"]
    assert await _versions(session_id) == (1, 1, [])


async def test_the_build_s_version_is_recorded_as_started_before_the_build_runs(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await _new_version(world, "v2")
    await world.idle(session_id)
    seen: list[SessionRecord | None] = []
    build = world.kind.build

    async def reading(rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        seen.append(await read_record(session_id))
        await build(rt, template, previous)

    monkeypatch.setattr(world.kind, "build", reading)
    await _moved(world, session_id, 2, moves=1)
    (inside,) = seen
    assert inside is not None
    assert (inside.agent_version, inside.built_version, inside.started_builds) == (2, 1, [2])


async def test_a_fork_s_build_is_handed_the_source_s_built_and_started_documents(world: SessionWorld) -> None:
    source = await _v2_failed_part_way(world)
    forked = str((await fork_session(source))["id"])
    await world.until_event(forked, "session.opened")
    assert _builds(world)[-1] == "build 2 after [1, 2]"
    assert await _versions(forked) == (2, 2, [])
    assert await _versions(source) == (2, 1, [2])


async def test_a_move_after_a_failed_move_names_the_version_the_failed_one_set(world: SessionWorld) -> None:
    session_id = await _v2_failed_part_way(world)
    await _new_version(world, "v3")
    await _moved(world, session_id, 3, moves=1)
    (moved,) = await world.events_named(session_id, "session.agent_version")
    assert moved.data == {"from": 2, "to": 3}
