"""Credentials in a session on a REAL Postgres and Redis: refreshed and placed again while the engine stays up.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection

from tai42_skeleton.connectors.runtime.refresh import SAFETY_MARGIN_SECONDS
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor import engine

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


def _connection(expires_in: float) -> ResolvedConnection:
    return ResolvedConnection(
        id="conn-1",
        connector_id="acme",
        shared=False,
        way="oauth",
        enabled_sub_services=[],
        expires_at=datetime.now(UTC) + timedelta(seconds=SAFETY_MARGIN_SECONDS + expires_in),
        credential=ConnectionCredential(),
    )


async def test_a_token_about_to_expire_is_resolved_and_placed_again_between_turns(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed: list[ResolvedConnection | None] = [_connection(0.5), _connection(3600), None]

    async def resolve(connector: str, owner: str) -> ResolvedConnection | None:
        return handed.pop(0) if len(handed) > 1 else handed[0]

    monkeypatch.setattr(engine, "resolve_signin_connection", resolve)
    world.kind.signin_connector = "acme"
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    async def placed_twice() -> bool:
        return world.kind.calls.count("place") >= 2

    await world.until(placed_twice)


async def test_a_refresh_that_refuses_writes_an_error_and_the_engine_goes_on(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed: list[ResolvedConnection | None] = [_connection(0.5)]

    async def resolve(connector: str, owner: str) -> ResolvedConnection | None:
        return handed.pop(0) if handed else None

    monkeypatch.setattr(engine, "resolve_signin_connection", resolve)
    world.kind.signin_connector = "acme"
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data["code"] == "credential_unresolved"
    assert refused.turn == 0
    assert await world.state(session_id) == "idle"


async def test_the_kind_s_listed_shared_connections_are_handed_and_recorded_on_the_turn_s_row(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved: list[tuple[str, str]] = []

    async def shared(setting: str, connection_id: str) -> ResolvedConnection:
        resolved.append((setting, connection_id))
        return _connection(3600).model_copy(update={"id": connection_id, "shared": True})

    monkeypatch.setattr(engine, "resolve_shared_connection", shared)
    monkeypatch.setenv("SCRIPTED_LINKS", '["conn-a", "conn-b"]')
    world.kind.connections_setting = "SCRIPTED_LINKS"
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    assert resolved == [("SCRIPTED_LINKS", "conn-a"), ("SCRIPTED_LINKS", "conn-b")]
    assert world.kind.credentials_seen[-1] == ["conn-a", "conn-b"]
    row = await get_run_index_store().get(f"turn-{session_id}-1")
    assert row is not None
    assert row.connections == [{"connection_id": "conn-a", "shared": True}, {"connection_id": "conn-b", "shared": True}]


async def test_a_sign_in_connection_the_resolver_refuses_leaves_the_input_unrun(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "the deployment's shared connection for acme is error: an administrator must reconnect it"

    async def refused(connector: str, owner: str) -> ResolvedConnection | None:
        raise ConnectionRefusedByResolverError(text)

    monkeypatch.setattr(engine, "resolve_signin_connection", refused)
    world.kind.signin_connector = "acme"
    session_id = await world.opened()
    await world.send(session_id, "hi")
    (refusal,) = await world.until_event(session_id, "error")
    assert (refusal.turn, refusal.data) == (0, {"code": "credential_unresolved", "message": text})
    assert "turn.started" not in [event.event for event in await world.events(session_id)]
    assert await world.state(session_id) == "idle"


async def test_a_listed_connection_the_resolver_refuses_leaves_the_input_unrun(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(setting: str, connection_id: str) -> ResolvedConnection:
        raise ConnectionRefusedByResolverError(f"connection {connection_id} is revoked")

    monkeypatch.setattr(engine, "resolve_shared_connection", refused)
    monkeypatch.setenv("SCRIPTED_LINKS", '["conn-a"]')
    world.kind.connections_setting = "SCRIPTED_LINKS"
    session_id = await world.opened()
    await world.send(session_id, "hi")
    (refusal,) = await world.until_event(session_id, "error")
    assert refusal.data == {"code": "credential_unresolved", "message": "connection conn-a is revoked"}
    assert "turn.started" not in [event.event for event in await world.events(session_id)]
