"""Credentials in a session on a REAL Postgres and Redis: refreshed and placed again while the engine stays up."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    ConnectionEntries,
    ConnectionEntry,
    ConnectionsSetting,
    EngineState,
    SessionRuntime,
)
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.time_testing import poll_until

from tai42_skeleton.connectors.runtime.refresh import SAFETY_MARGIN_SECONDS
from tai42_skeleton.sessions.actor import compute, engine

from .._fakes.stored_connections import stored
from ..connectors.conftest import make_form_record
from .conftest import (
    SessionWorld,
    hold_ended,
    holder_lost,
    resolved_connection,
    taken_by_the_next_holder,
    turn_held_open,
    turn_row,
)

pytestmark = pytest.mark.integration

_LINKS = ConnectionsSetting(name="SCRIPTED_LINKS", entries=ConnectionEntries)


def _signs_in_with(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, connector: str) -> None:
    """The world's kind names ``connector`` as its sign-in; its create reaches no way host, no connector installed."""

    async def no_way_hosts(kind: object, owner: str) -> list[str]:
        return []

    monkeypatch.setattr(compute, "session_way_hosts", no_way_hosts)
    world.kind.signin_connector = connector


def _connection(expires_in: float) -> ResolvedConnection:
    """The owner's connection, its token due for a refresh ``expires_in`` seconds from now."""
    return resolved_connection(
        shared=False, expires_at=datetime.now(UTC) + timedelta(seconds=SAFETY_MARGIN_SECONDS + expires_in)
    )


def _every_listed_connection_stands_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load_connection(connection_id: str, *, include_expired: bool) -> StoredConnection:
        return stored(make_form_record(visibility="shared"))

    monkeypatch.setattr(engine, "load_connection", load_connection)


async def test_a_token_about_to_expire_is_resolved_and_placed_again_between_turns(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed: list[ResolvedConnection | None] = [_connection(0.5), _connection(3600), None]

    async def resolve(connector: str, owner: str) -> ResolvedConnection | None:
        return handed.pop(0) if len(handed) > 1 else handed[0]

    monkeypatch.setattr(engine, "resolve_signin_connection", resolve)
    _signs_in_with(world, monkeypatch, "acme")
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    async def placed_twice() -> bool:
        return world.kind.calls.count("place") >= 2

    await poll_until(placed_twice)


async def test_a_refresh_that_refuses_writes_an_error_and_the_engine_goes_on(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed: list[ResolvedConnection | None] = [_connection(0.5)]

    async def resolve(connector: str, owner: str) -> ResolvedConnection | None:
        return handed.pop(0) if handed else None

    monkeypatch.setattr(engine, "resolve_signin_connection", resolve)
    _signs_in_with(world, monkeypatch, "acme")
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data["code"] == "credential_unresolved"
    assert refused.turn == 0
    assert await world.state(session_id) == "idle"


def _lists_two_shared_connections(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The world's kind lists ``conn-a`` and ``conn-b``, both shared; each resolve's setting and connection."""
    resolved: list[tuple[str, str]] = []

    async def shared(setting: str, connection_id: str) -> ResolvedConnection:
        resolved.append((setting, connection_id))
        return _connection(3600).model_copy(update={"id": connection_id, "shared": True})

    monkeypatch.setattr(engine, "resolve_shared_connection", shared)
    _every_listed_connection_stands_shared(monkeypatch)
    monkeypatch.setenv("SCRIPTED_LINKS", '[{"connection_id": "conn-a"}, {"connection_id": "conn-b"}]')
    world.kind.connections_setting = _LINKS
    return resolved


_BOTH_USED = [{"connection_id": "conn-a", "shared": True}, {"connection_id": "conn-b", "shared": True}]


async def test_the_kind_s_listed_shared_connections_are_handed_and_recorded_on_the_turn_s_row(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _lists_two_shared_connections(world, monkeypatch)
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    assert resolved == [("SCRIPTED_LINKS", "conn-a"), ("SCRIPTED_LINKS", "conn-b")]
    assert world.kind.credentials_seen[-1] == ["conn-a", "conn-b"]
    assert world.kind.entries_seen[-1] == [
        ConnectionEntry(connection_id="conn-a"),
        ConnectionEntry(connection_id="conn-b"),
    ]
    assert (await turn_row(session_id, 1)).connections == _BOTH_USED


async def test_a_turn_taken_over_keeps_the_connections_its_row_was_opened_with(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lists_two_shared_connections(world, monkeypatch)
    session_id, _, task = await turn_held_open(world, "deploy")
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.connections) == ("running", _BOTH_USED)
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.connections) == ("success", _BOTH_USED)


async def test_a_sign_in_connection_the_resolver_refuses_leaves_the_input_unrun(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "the shared account for Acme: the sign-in could not be renewed: the grant was revoked"

    async def refused(connector: str, owner: str) -> ResolvedConnection | None:
        raise ConnectionRefusedByResolverError(text)

    monkeypatch.setattr(engine, "resolve_signin_connection", refused)
    _signs_in_with(world, monkeypatch, "acme")
    session_id = await world.opened()
    await world.send(session_id, "hi")
    (refusal,) = await world.until_event(session_id, "error")
    assert (refusal.turn, refusal.data) == (0, {"code": "credential_unresolved", "message": text})
    assert "turn.started" not in await world.event_names(session_id)
    assert await world.state(session_id) == "idle"


async def test_a_listed_connection_the_resolver_refuses_leaves_the_input_unrun(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(setting: str, connection_id: str) -> ResolvedConnection:
        raise ConnectionRefusedByResolverError(f"connection {connection_id} is not shared")

    monkeypatch.setattr(engine, "resolve_shared_connection", refused)
    _every_listed_connection_stands_shared(monkeypatch)
    monkeypatch.setenv("SCRIPTED_LINKS", '[{"connection_id": "conn-a"}]')
    world.kind.connections_setting = _LINKS
    session_id = await world.opened()
    await world.send(session_id, "hi")
    (refusal,) = await world.until_event(session_id, "error")
    assert refusal.data == {"code": "credential_unresolved", "message": "connection conn-a is not shared"}
    assert "turn.started" not in await world.event_names(session_id)


async def test_a_bare_connection_id_in_the_setting_leaves_the_input_unrun(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCRIPTED_LINKS", '["conn-a"]')
    world.kind.connections_setting = _LINKS
    session_id = await world.opened()
    await world.send(session_id, "hi")
    (refusal,) = await world.until_event(session_id, "error")
    assert refusal.data == {"code": "credential_unresolved", "message": "SCRIPTED_LINKS: 0: Input should be an object"}
    assert "turn.started" not in await world.event_names(session_id)
