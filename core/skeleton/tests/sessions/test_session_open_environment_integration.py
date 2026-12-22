"""A template's environment at every door that gives a session a stored version, on a REAL Postgres and Redis.

The open, a fire's open, a record key's open, the fork and the version move each refuse a stored version whose
environment its kind, the acting person's environment reach or the deployment's images do not allow at that moment: no
record is written, and a session refused its move keeps its version. The move also refuses a version of another kind
than the session's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from tai42_contract.agent_kinds import KindCapabilities
from tai42_contract.sandbox.models import PreparedEnvironmentPackages
from tai42_contract.sessions import AgentTemplateBody, TemplateEnvironment
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import fork_session, move_session_version, open_session
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.operations.sessions.session_open import fire_session_opened, record_key_session_opened
from tai42_skeleton.sessions.kind_registry import register_agent_kind
from tai42_skeleton.sessions.store import count_open_sessions_of_agent, read_record
from tai42_skeleton.sessions.template_store import agent_template_store

from ..operations.sessions._kinds import kind_item
from ._scripted_kind import ScriptedKind
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_BASE_REACH_REFUSAL = "your environment reach is the base image only; packages or an image are not yours to set"
_LISTED_IMAGE = "registry.example/tools:1"
_UNLISTED_IMAGE = "registry.example/unlisted:1"
_PACKAGED = TemplateEnvironment(packages=PreparedEnvironmentPackages(pip=["x"]))

#: The version of the world's template a case stores its environment as.
_SECOND = 2


@dataclass(frozen=True)
class _Sessions:
    """The sessions a door acts on: one of the first version, which sets nothing, and one of the second."""

    plain: str
    second: str


#: Each door by its name, handed the template's name and its sessions already open.
_DOORS: dict[str, Callable[[str, _Sessions], Awaitable[object]]] = {
    "open": lambda agent, sessions: open_session(agent=agent),
    "fire": lambda agent, sessions: fire_session_opened(agent),
    "record key": lambda agent, sessions: record_key_session_opened(
        agent, RecordKeyClaim(kind="route", name="line", key="alice")
    ),
    "fork": lambda agent, sessions: fork_session(sessions.second),
    "move": lambda agent, sessions: move_session_version(sessions.plain, version=_SECOND),
}


async def _save(world: SessionWorld, environment: TemplateEnvironment, *, kind: str | None = None) -> None:
    """A new active version of the world's template with ``environment``, of the world's kind where none is given."""
    body = AgentTemplateBody(kind=kind or world.kind.name, instructions="be brief", environment=environment)
    await agent_template_store().save_version(world.agent, body)


def _set(monkeypatch: pytest.MonkeyPatch, setting: str, value: str) -> None:
    monkeypatch.setenv(setting, value)
    reset_all_settings()


async def _agent_version(session_id: str) -> int:
    record = await read_record(session_id)
    assert record is not None
    return record.agent_version


async def _version_moves(session_id: str) -> int:
    """The version moves ever written for ``session_id``."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM session_commands WHERE session_id = %s AND kind = 'agent_version'", (session_id,)
        )
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def _refused(world: SessionWorld, act: Awaitable[object], refusal: str) -> None:
    """``act`` is refused with ``refusal`` alone, and the template's open sessions stay as they were."""
    before = await count_open_sessions_of_agent(world.agent)
    with pytest.raises(BadRequestError, match=f"^{re.escape(refusal)}$") as refused:
        await act
    assert not refused.value.extra
    assert await count_open_sessions_of_agent(world.agent) == before


@pytest.mark.parametrize("door", list(_DOORS))
async def test_each_door_refuses_a_stored_environment_beyond_the_person_s_reach_now(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    plain = await world.opened_with_a_turn()
    await _save(world, _PACKAGED)
    sessions = _Sessions(plain=plain, second=await world.opened_with_a_turn())
    _set(monkeypatch, "TAI_AGENTS_ENVIRONMENT_REACH", "base")
    await _refused(world, _DOORS[door](world.agent, sessions), _BASE_REACH_REFUSAL)
    assert (await _agent_version(plain), await _version_moves(plain)) == (1, 0)


async def test_at_the_base_reach_a_version_that_sets_nothing_opens_and_is_moved_to(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch, "TAI_AGENTS_ENVIRONMENT_REACH", "base")
    session_id = await world.opened_with_a_turn()
    await _save(world, TemplateEnvironment())
    await move_session_version(session_id, version=_SECOND)
    await world.until_event(session_id, "session.agent_version")
    assert await _agent_version(session_id) == _SECOND


async def test_an_image_outside_the_deployment_s_images_now_is_refused_naming_them_and_a_listed_one_opens(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.kind.capabilities = KindCapabilities(custom_image=True)
    _set(monkeypatch, "TAI_AGENTS_ENVIRONMENT_REACH", "custom")
    _set(monkeypatch, "TAI_SANDBOX_IMAGES", json.dumps([_LISTED_IMAGE]))
    plain = await world.opened_with_a_turn()
    await _save(world, TemplateEnvironment(image=_UNLISTED_IMAGE))
    refusal = f"image {_UNLISTED_IMAGE} is not one of the deployment's allowed images ({_LISTED_IMAGE})"
    await _refused(world, open_session(agent=world.agent), refusal)
    await _refused(world, move_session_version(plain, version=_SECOND), refusal)
    assert (await _agent_version(plain), await _version_moves(plain)) == (1, 0)
    await _save(world, TemplateEnvironment(image=_LISTED_IMAGE))
    assert await world.state(await world.opened()) == "idle"


async def test_an_image_for_a_kind_that_takes_none_is_refused(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch, "TAI_SANDBOX_IMAGES", json.dumps([_LISTED_IMAGE]))
    await _save(world, TemplateEnvironment(image=_LISTED_IMAGE))
    await _refused(world, open_session(agent=world.agent), f"kind {world.kind.name} takes no custom image")


async def test_a_move_to_a_version_of_another_kind_is_refused_and_the_session_keeps_its_version(
    world: SessionWorld,
) -> None:
    plain = await world.opened_with_a_turn()
    other = ScriptedKind(f"{world.kind.name}-other")
    register_agent_kind(other, kind_item(other.name))
    await _save(world, TemplateEnvironment(), kind=other.name)
    refusal = (
        f"version {_SECOND} of agent {world.agent} is of kind {other.name}; this session runs kind {world.kind.name}"
    )
    await _refused(world, move_session_version(plain, version=_SECOND), refusal)
    assert (await _agent_version(plain), await _version_moves(plain)) == (1, 0)
