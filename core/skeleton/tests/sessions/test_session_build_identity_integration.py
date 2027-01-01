"""The build reads the stored files it pins as the session's identity on a REAL Postgres and Redis, at every door.

With the ownership rule on, the kind's build reads a stored file of the session's owner through the one check, so
the read passes only where the session's identity is bound around the build. The open, the fork, the wake and the move
each run a build; each test makes its door's build the first that reads.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.sessions import AgentTemplate, AgentTemplateBody
from tai42_kit.time_testing import poll_until
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control.deployment import DEPLOYMENT_KIND, DEPLOYMENT_PRINCIPAL
from tai42_skeleton.operations.sessions import fork_session, move_session_version, open_session
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.storage.stored_files import check_stored_file_use

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from ..ownership._acts_world import add_principal
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

PINNED = "docs/notes.md"


@pytest.fixture(autouse=True)
async def owner_s_stored_file(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """``PINNED`` stored as the sessions' owner's, with the ownership rule on and the owner's principal row there."""
    await add_principal(DEPLOYMENT_PRINCIPAL, kind=DEPLOYMENT_KIND)
    files = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    files.own(PINNED, DEPLOYMENT_PRINCIPAL)
    set_ownership_gate(monkeypatch, enable=True)
    yield
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = %s", (DEPLOYMENT_PRINCIPAL,))
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = %s", (DEPLOYMENT_PRINCIPAL,))


def builds_read_the_stored_file(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make each later build read ``PINNED`` through the one check first; each id read, in order."""
    read: list[str] = []
    build = world.kind.build

    async def reading(rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        await check_stored_file_use(PINNED)
        read.append(PINNED)
        await build(rt, template, previous)

    monkeypatch.setattr(world.kind, "build", reading)
    return read


async def _failures_once_settled(
    world: SessionWorld, session_id: str, event: str, *, failures_before: int = 0
) -> list[dict[str, Any]]:
    """Wait for ``session_id``'s ``event`` or a failure past its first ``failures_before``; each failure's data."""

    async def settled() -> bool:
        names = await world.event_names(session_id)
        return event in names or names.count("session.failed") > failures_before

    await poll_until(settled)
    return [failed.data for failed in await world.events_named(session_id, "session.failed")]


async def test_the_open_s_build_reads_its_stored_file_as_the_session_s_identity(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = builds_read_the_stored_file(world, monkeypatch)
    session_id = str((await open_session(agent=world.agent))["id"])
    assert await _failures_once_settled(world, session_id, "session.opened") == []
    assert read == [PINNED]


async def test_the_fork_s_build_reads_its_stored_file_as_the_session_s_identity(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await world.opened_with_a_turn()
    read = builds_read_the_stored_file(world, monkeypatch)
    forked = str((await fork_session(source))["id"])
    assert await _failures_once_settled(world, forked, "session.opened") == []
    assert read == [PINNED]


async def test_the_wake_s_build_reads_its_stored_file_as_the_session_s_identity(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.kind.build_raises = "no disk"
    session_id = str((await open_session(agent=world.agent))["id"])
    await world.until_event(session_id, "session.failed")
    world.kind.build_raises = None
    read = builds_read_the_stored_file(world, monkeypatch)
    await world.send(session_id, "hi")
    failures = await _failures_once_settled(world, session_id, "turn.ended", failures_before=1)
    assert failures == [{"code": "open_failed", "message": "no disk"}]
    assert read == [PINNED]


async def test_the_move_s_build_reads_its_stored_file_as_the_session_s_identity(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.idle(session_id)
    read = builds_read_the_stored_file(world, monkeypatch)
    await move_session_version(session_id, 2)
    assert await _failures_once_settled(world, session_id, "session.agent_version") == []
    assert read == [PINNED]
