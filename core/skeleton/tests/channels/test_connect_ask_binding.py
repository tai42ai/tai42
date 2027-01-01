"""A session's connect ask for a channel's account: the route it writes, the move it asks about, what it refuses."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.connectors import ConnectAsk, ConnectAskConfirm, ConnectionRecord
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.execution import RunsAsWriteError
from tai42_skeleton.channels import connect_ask_binding
from tai42_skeleton.channels.connect_ask_binding import bind_connect_ask, register_connect_ask_binding
from tai42_skeleton.connectors import connect_ask_steps
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.conversations import route_writes
from tai42_skeleton.conversations.route_writes import RouteAccountTakenError, RouteWriteRefusedError
from tai42_skeleton.operations.api_keys import keys as key_doors

from .._fakes.access_control_gate import set_access_control
from .._fakes.addressing_channels import DeliverOnlyChannel
from .._fakes.caller_identity import bound_caller_identity
from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import (
    RECORD_LOCK_SQL,
    FakeAccessControlPg,
    FakeRedis,
    SpyApiKeyProvider,
    install_access_control_stores,
)
from ..connectors.conftest import make_form_record
from ..conversations.conftest import RoutingRowsManager

ASKED = "usr-1"
OTHER = "usr-2"
CONNECTION = "00000000-0000-4000-8000-000000000001"
RECONNECTED = "00000000-0000-4000-8000-000000000002"
ACCOUNT = "+1555 000_AB"
MINTED = "line-1555-000-ab"
ASK = ConnectAsk(ask_id="a-1", session_id="s-1", addressee=ASKED)
CONFIRMED = ConnectAsk(ask_id="a-1", session_id="s-1", addressee=ASKED, confirm=True)


class _Page(DeliverOnlyChannel):
    connector_id: str | None = None

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:  # pragma: no cover - unused
        return self.outcome(delivery, [])


class _Line(_Page):
    connector_id = "acme"


def _connection(
    connection_id: str = CONNECTION, *, owner: str = ASKED, connector_id: str = "acme", account: str | None = ACCOUNT
) -> ConnectionRecord:
    made = make_form_record(connection_id=connection_id, connector_id=connector_id, owner=owner, single=None)
    return made.model_copy(update={"account_identity": account})


def _route(name: str = "typed-name", *, owner: str = ASKED, **fields: Any) -> ConversationRoute:
    given = {
        "door": "channel:line",
        "target_kind": "session",
        "target_name": "s-1",
        "connection_id": CONNECTION,
        "our_identity": ACCOUNT,
        "runs_as": "own-key",
        "runs_as_fingerprint": "fp-own",
        **fields,
    }
    return ChannelConversationRoute.model_validate({"route_name": name, "owner": owner, **given})


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """Access control on, the two persons each holding one scope."""
    set_access_control(monkeypatch, enable=True)
    fake = FakeAccessControlPg()
    fake.add_route("/a", "scope-a")
    for principal in (ASKED, OTHER):
        fake.add_principal(principal, kind="human", display_name=principal)
        fake.add_policy(principal, scopes=["scope-a"])
    install_access_control_stores(monkeypatch, fake, FakeRedis(strings={}, hashes={}))
    return fake


@pytest.fixture
def keys(pg: FakeAccessControlPg, monkeypatch: pytest.MonkeyPatch) -> SpyApiKeyProvider:
    async def _recorded(_user_id: str, _body: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(key_doors, "_record_policy_version", _recorded)
    provider = SpyApiKeyProvider()
    install_sole_identity_provider(provider)
    return provider


@pytest.fixture
def routes(process_app_bound: TaiMCP, monkeypatch: pytest.MonkeyPatch) -> Iterator[RoutingRowsManager]:
    manager = RoutingRowsManager()
    monkeypatch.setattr(connect_ask_binding, "get_conversations_manager", lambda: manager)
    held = {record.connection_id: record for record in (_connection(), _connection(RECONNECTED))}

    async def _load(connection_id: str) -> StoredConnection:
        if connection_id not in held:
            raise ConnectionNotFoundError(connection_id)
        return StoredConnection(facts=held[connection_id], blob=b"sealed", session_expires_at=None)

    monkeypatch.setattr(route_writes, "load_connection", _load)
    registry = process_app_bound._channel_registry
    registry.reset()
    registry.register("line", _Line())
    registry.register("page", _Page())
    yield manager
    registry.reset()


async def _bind(record: ConnectionRecord, ask: ConnectAsk = ASK) -> None:
    with bound_caller_identity(ASKED):
        await bind_connect_ask(record, ask)


async def test_an_account_no_route_answers_for_gets_one_of_the_asked_person_s(routes, keys, pg):
    await _bind(_connection())

    assert set(routes.rows) == {MINTED}
    row = routes.rows[MINTED]
    (key,) = keys.identities
    fingerprint = pg.policy_body(key)["policy_data"][KEY_FINGERPRINT_CLAIM]
    assert row == _route(MINTED, runs_as=key, runs_as_fingerprint=fingerprint)
    assert (row.owner, row.visibility, row.initial_mode) == (ASKED, "private", "agent")


async def test_the_created_route_s_key_is_the_asked_person_s_with_their_grants(routes, keys, pg):
    await _bind(_connection())

    ((key, description),) = keys.identities.items()
    assert re.fullmatch(rf"route {MINTED} [0-9a-f]{{8}}", key)
    assert description == f"route {MINTED}"
    assert keys.provision_owners == {key: ASKED}
    body = pg.policy_body(key)
    assert (body["scopes"], body["policy_data"][OWNER_USER_ID_CLAIM]) == (["scope-a"], ASKED)


async def test_the_key_is_minted_and_the_route_written_under_the_route_s_lock(routes, keys, pg, monkeypatch):
    locked_at: list[bool] = []
    put, provision = routes.put_route, keys.provision

    async def _put(route: ConversationRoute) -> bool:
        locked_at.append(RECORD_LOCK_SQL in pg.executed)
        return await put(route)

    async def _provision(user_id: str, description: str, *, owner_user_id: str) -> str:
        locked_at.append(RECORD_LOCK_SQL in pg.executed)
        return await provision(user_id, description, owner_user_id=owner_user_id)

    monkeypatch.setattr(routes, "put_route", _put)
    monkeypatch.setattr(keys, "provision", _provision)

    await _bind(_connection())

    assert locked_at == [True, True]


async def test_with_access_control_off_the_created_route_names_no_key(routes, monkeypatch):
    set_access_control(monkeypatch, enable=False)
    connection = _connection(owner=DEPLOYMENT_PRINCIPAL)

    async def _load(_connection_id: str) -> StoredConnection:
        return StoredConnection(facts=connection, blob=b"sealed", session_expires_at=None)

    monkeypatch.setattr(route_writes, "load_connection", _load)

    await bind_connect_ask(connection, ASK)

    row = routes.rows[MINTED]
    assert (row.owner, row.runs_as, row.runs_as_fingerprint) == (DEPLOYMENT_PRINCIPAL, None, None)


async def test_the_person_s_own_route_to_this_session_takes_the_connection_and_keeps_the_rest(routes, keys):
    standing = _route(locale="he", visibility="shared", shared_with=[OTHER])
    routes.rows["typed-name"] = standing

    await _bind(_connection(RECONNECTED))

    assert routes.rows == {"typed-name": standing.model_copy(update={"connection_id": RECONNECTED})}
    assert keys.identities == {}


@pytest.mark.parametrize(
    ("target_kind", "target_name"), [("session", "s-2"), ("agent", "assistant"), ("tool", "echo-tool")]
)
async def test_a_route_to_another_target_asks_before_it_is_moved(routes, keys, target_kind, target_name):
    standing = _route(target_kind=target_kind, target_name=target_name, connection_id=RECONNECTED)
    routes.rows["typed-name"] = standing

    with pytest.raises(ConnectAskConfirm) as asked:
        await _bind(_connection())

    assert asked.value.text == f"{ACCOUNT} is routed to {target_kind} {target_name}. Move it to this session?"
    assert routes.rows == {"typed-name": standing}

    await _bind(_connection(), CONFIRMED)

    assert routes.rows == {"typed-name": _route()}
    assert keys.identities == {}


async def test_a_move_keeps_an_agent_s_programs_and_leaves_a_tool_s(routes, keys):
    programs: dict[str, Any] = {"start_expr": {"content": "{text: .message}"}, "reply_expr": {"content": ".text"}}
    routes.rows["typed-name"] = _route(target_kind="agent", target_name="assistant", locale="he", **programs)
    await _bind(_connection(), CONFIRMED)
    assert routes.rows["typed-name"] == _route(locale="he", **programs)

    routes.rows["typed-name"] = _route(
        target_kind="tool",
        target_name="echo-tool",
        locale="he",
        cancel_expr={"content": "[]"},
        extras_expr={"content": "{}"},
        **programs,
    )
    await _bind(_connection(), CONFIRMED)
    assert routes.rows["typed-name"] == _route(locale="he")


async def test_a_route_whose_key_was_emptied_is_refused_by_the_write_rule(routes, keys):
    standing = _route(runs_as=None, runs_as_fingerprint=None)
    routes.rows["typed-name"] = standing

    with pytest.raises(RunsAsWriteError, match="needs a key to run as: set runs_as"):
        await _bind(_connection())

    assert routes.rows == {"typed-name": standing}


async def test_an_account_another_person_s_route_answers_for_is_taken(routes, keys):
    standing = _route(owner=OTHER)
    routes.rows["typed-name"] = standing

    with pytest.raises(RouteAccountTakenError) as taken:
        await _bind(_connection(), CONFIRMED)

    assert str(taken.value) == f"{ACCOUNT} is routed by typed-name"
    assert (routes.rows, keys.identities) == ({"typed-name": standing}, {})


async def test_a_route_of_another_account_under_the_minted_name_is_never_written_over(routes, keys):
    standing = _route(MINTED, our_identity="+1555 000 AB")
    routes.rows[MINTED] = standing

    with pytest.raises(RouteWriteRefusedError) as refused:
        await _bind(_connection(), CONFIRMED)

    assert str(refused.value) == f"route {MINTED} stands and does not answer for {ACCOUNT}"
    assert (routes.rows, keys.identities) == ({MINTED: standing}, {})


async def test_an_account_whose_route_was_deleted_is_bound_again_under_a_key_of_its_own(routes, keys):
    await _bind(_connection())
    first = routes.rows.pop(MINTED)

    await _bind(_connection())

    second = routes.rows[MINTED]
    assert second.runs_as != first.runs_as
    assert set(keys.identities) == {first.runs_as, second.runs_as}


async def test_a_connection_with_no_account_identity_is_refused(routes, keys):
    with pytest.raises(RouteWriteRefusedError, match=rf"^connection {CONNECTION} has no account identity$"):
        await _bind(_connection(account=None))


async def test_a_connector_no_channel_names_binds_nothing(routes, keys):
    await _bind(_connection(connector_id="mail"))

    assert (routes.rows, keys.identities) == ({}, {})


def test_the_step_is_registered_on_the_connect_ask_seam(process_app_bound: TaiMCP) -> None:
    with connect_ask_steps.registrations_fresh():
        register_connect_ask_binding()

        assert connect_ask_steps.connect_ask_steps() == (bind_connect_ask,)
