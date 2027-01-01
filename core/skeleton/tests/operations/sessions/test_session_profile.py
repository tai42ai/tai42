"""The sandbox profile a session is made from: read once in its template owner's reach, at the open's and the fork's
door alike."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.responses import Response
from tai42_contract.sandbox import SandboxPolicy
from tai42_contract.sandbox_profiles import SandboxProfile
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership

from tai42_skeleton.db import locks as db_locks
from tai42_skeleton.operations.limits.effective import EffectiveLimits, LimitValues
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.sessions import session_fork, session_open
from tai42_skeleton.routers import sessions as router
from tai42_skeleton.sandbox_profiles import resolve
from tai42_skeleton.sessions import kind_registry, network_tier
from tai42_skeleton.sessions.template_store import agent_template_store

from ..._fakes.advisory_locks import FakeAdvisoryLocks
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import every_role_reads_every_feature
from ..._fakes.sandbox_profiles import profile_of, stand_profiles
from ..._http_requests import json_request
from ..._http_responses import response_data, response_error
from ._kinds import NeutralKind, kind_item

pytestmark = pytest.mark.usefixtures("versioning_pg")


@pytest.fixture(autouse=True)
def profiles(monkeypatch: pytest.MonkeyPatch) -> dict[str, SandboxProfile]:
    """Alice's profiles beside ``default`` and one of bob's, the ownership rule on and every role reading all."""
    every_role_reads_every_feature(monkeypatch)
    return stand_profiles(
        monkeypatch,
        profile_of("small", owner="alice", network="internal", cpu=0.5, memory_mb=512, disk_class="fast"),
        profile_of("off", owner="alice", enabled=False),
        profile_of("theirs", owner="bob"),
    )


@pytest.fixture(autouse=True)
def reach(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The network reach of each opener by name, ``open`` where none is given, under the ceiling ``egress``."""
    reaches: dict[str, str] = {}

    async def effective(principal_id: str) -> EffectiveLimits:
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=(principal_id,)),
            values=LimitValues.model_validate(
                {
                    "max_open_sessions": 5,
                    "max_agents": 5,
                    "max_lifetime_seconds": 3600,
                    "network_reach": reaches.get(principal_id, "open"),
                    "environment_reach": "custom",
                    "share_with_everyone": True,
                    "max_publications": 20,
                    "max_apps": 5,
                    "max_publication_version_bytes": 268435456,
                    "publish_not_live": False,
                }
            ),
        )

    policy = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)
    app = SimpleNamespace(sandboxes=SimpleNamespace(sandbox_policy=lambda: policy))
    monkeypatch.setattr(network_tier, "instance", SimpleNamespace(app=app))
    monkeypatch.setattr(session_open, "effective_limits", effective)
    return reaches


@pytest.fixture(autouse=True)
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What each opened record is written from; the store, the hold and the source of a fork stand in."""
    records: list[dict[str, Any]] = []

    async def insert(**given: Any) -> str:
        records.append(given)
        return "s-new"

    source = SimpleNamespace(agent="assistant", agent_version=1, keep_running=False)
    monkeypatch.setattr(db_locks, "pinned_connection", FakeAdvisoryLocks().pinned_connection)
    monkeypatch.setattr(session_open, "insert_counted", insert)
    monkeypatch.setattr(session_fork, "reached_session", AsyncMock(return_value=source))
    monkeypatch.setattr(session_fork, "fork_refusal", lambda _record, _now: None)
    monkeypatch.setattr(session_fork, "refuse_busy", lambda _record: None)
    for door in (session_open, session_fork):
        monkeypatch.setattr(door, "hold_and_serve", AsyncMock())
        monkeypatch.setattr(door, "read_record", AsyncMock(return_value=SimpleNamespace(id="s-new")))
        monkeypatch.setattr(door, "session_view", AsyncMock(return_value={"id": "s-new"}))
    return records


async def _template(profile: str | None) -> None:
    """Alice's template ``assistant``, shared with bob, naming ``profile``."""
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    body = AgentTemplateBody(kind="neutral", instructions="be brief", sandbox_profile=profile)
    ownership = AgentTemplateOwnership(owner="alice", visibility="shared", shared_with=["bob"])
    await agent_template_store().create("assistant", body, ownership)


async def _open() -> Response:
    return await router.open_session(json_request("POST", "/api/sessions", body={"agent": "assistant"}))


async def _fork() -> Response:
    return await router.fork_session(json_request("POST", "/api/sessions/s-1/fork", body={}, session_id="s-1"))


each_door = pytest.mark.parametrize("door", [_open, _fork], ids=["open", "fork"])


@each_door
async def test_a_sharee_s_session_is_made_from_the_owner_s_profile_read_once(
    door: Callable[[], Awaitable[Response]],
    written: list[dict[str, Any]],
    profiles: dict[str, SandboxProfile],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _template("small")
    read = AsyncMock(side_effect=resolve.read_profile)
    monkeypatch.setattr(resolve, "read_profile", read)
    with bound_caller_identity("bob"):
        answer = await door()
    assert (answer.status_code, response_data(answer)) == (200, {"id": "s-new"})
    (record,) = written
    assert (record["profile"], record["network"]) == (profiles["small"], "internal")
    read.assert_awaited_once_with("small")


@pytest.mark.parametrize(("reached", "network"), [("open", "egress"), ("tools-only", "none")])
async def test_a_template_naming_no_profile_opens_under_the_default_at_the_most_the_opener_s_reach_allows(
    reached: str,
    network: str,
    written: list[dict[str, Any]],
    profiles: dict[str, SandboxProfile],
    reach: dict[str, str],
) -> None:
    await _template(None)
    reach["bob"] = reached
    with bound_caller_identity("bob"):
        assert (await _open()).status_code == 200
    (record,) = written
    assert (record["profile"], record["network"]) == (profiles["default"], network)


@each_door
@pytest.mark.parametrize(
    ("named", "status", "text"),
    [
        ("theirs", 404, "sandbox profile theirs is not yours or does not exist"),
        ("off", 409, "sandbox profile off is disabled"),
        ("old", 404, "sandbox profile old does not exist (deleted)"),
    ],
)
async def test_a_profile_the_template_s_owner_may_not_use_refuses_the_session_whoever_opens_it(
    door: Callable[[], Awaitable[Response]], named: str, status: int, text: str, written: list[dict[str, Any]]
) -> None:
    await _template(named)
    for opener in ("alice", "bob"):
        with bound_caller_identity(opener):
            refused = await door()
        assert (refused.status_code, response_error(refused)) == (status, text)
    assert written == []


@each_door
async def test_a_profile_s_network_above_the_opener_s_reach_refuses_the_session(
    door: Callable[[], Awaitable[Response]], written: list[dict[str, Any]], reach: dict[str, str]
) -> None:
    await _template("small")
    reach["bob"] = "tools-only"
    with bound_caller_identity("bob"):
        refused = await door()
    text = "your network reach is platform tools only; agent assistant asks for network internal"
    assert (refused.status_code, response_error(refused)) == (400, text)
    assert written == []


async def test_a_pointer_moved_to_another_profile_is_read_at_the_next_open_alone(
    written: list[dict[str, Any]], profiles: dict[str, SandboxProfile]
) -> None:
    await _template(None)
    with bound_caller_identity("alice"):
        await _open()
        moved = AgentTemplateBody(kind="neutral", instructions="be brief", sandbox_profile="small")
        await agent_template_store().save_version("assistant", moved)
        await _open()
    assert [record["profile"] for record in written] == [profiles["default"], profiles["small"]]
