"""A channel route names its connection: what each write takes and refuses, and what the reads say of it."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.conversations import ChannelConversationRoute

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.conversations import backup, route_connection, route_writes
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, ConflictError

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.addressing_channels import DeliverOnlyChannel
from .._fakes.caller_identity import bound_caller_identity
from .conftest import RoutingRowsManager

ACCOUNT = "+15550001111"


class _Connected(DeliverOnlyChannel):
    connector_id = "acme"


class _Typed(DeliverOnlyChannel):
    connector_id = None


class _Channels:
    """Three channels: ``line`` and ``desk`` of one connector each, ``page`` of none."""

    def __init__(self) -> None:
        desk = _Connected()
        desk.connector_id = "other"
        self._channels = {"line": _Connected(), "desk": desk, "page": _Typed()}

    def get(self, name: str) -> Any:
        return self._channels[name]

    def names(self) -> list[str]:
        return sorted(self._channels)


class Connections:
    """The stored connections under short ids, read as the store and the resolver read them.

    ``resolved`` lists the resolver's reads.
    """

    def __init__(self) -> None:
        self.facts: dict[str, ConnectionFacts] = {}
        self.resolved: list[tuple[str, str]] = []

    def hold(
        self,
        connection_id: str,
        *,
        owner: str = DEPLOYMENT_PRINCIPAL,
        account: str | None = ACCOUNT,
        connector_id: str = "acme",
        shared: bool = False,
        state: Any = "connected",
    ) -> None:
        made = datetime(2026, 1, 1, tzinfo=UTC)
        self.facts[connection_id] = ConnectionFacts.model_construct(
            connection_id=connection_id,
            connector_id=connector_id,
            connector_display_name="Acme",
            way="key",
            kind="form",
            owner=owner,
            visibility="shared" if shared else "private",
            shared_with="*" if shared else None,
            account_identity=account,
            single=None,
            state=state,
            state_text=None,
            created_at=made,
            credential_written_at=made,
        )

    async def load(self, connection_id: str) -> StoredConnection:
        if connection_id not in self.facts:
            raise ConnectionNotFoundError(connection_id)
        return StoredConnection(facts=self.facts[connection_id], blob=b"sealed", session_expires_at=None)

    async def resolve(self, connection_id: str, principal: str) -> object:
        self.resolved.append((connection_id, principal))
        facts = self.facts.get(connection_id)
        if facts is None or not (facts.shared or facts.owner == principal):
            raise ConnectionRefusedByResolverError(f"connection {connection_id} is not yours")
        return object()


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> Connections:
    held = Connections()
    monkeypatch.setattr(route_writes, "load_connection", held.load)
    monkeypatch.setattr(route_connection, "load_connection", held.load)
    monkeypatch.setattr(route_connection, "resolve_named_connection", held.resolve)
    return held


@pytest.fixture
def routes(wired: RoutingRowsManager, connections: Connections, monkeypatch: pytest.MonkeyPatch) -> RoutingRowsManager:
    monkeypatch.setattr(instance.app, "channels", _Channels())
    monkeypatch.setattr(backup, "get_conversations_manager", lambda: wired)
    monkeypatch.setattr(backup, "RunsAsScan", lambda: SimpleNamespace(assert_usable=_usable))
    return wired


async def _usable(*_args: object, **_kwargs: object) -> None:
    return None


async def _create(route_name: str = "r", channel: str = "line", **fields: Any) -> dict[str, Any]:
    return await ops.create_conversation_route(
        route_name=route_name,
        door=f"channel:{channel}",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        **fields,
    )


def _row(route_name: str = "r", **fields: Any) -> ChannelConversationRoute:
    given = {
        "door": "channel:line",
        "connection_id": "c-1",
        "our_identity": ACCOUNT,
        "owner": DEPLOYMENT_PRINCIPAL,
        **fields,
    }
    return ChannelConversationRoute.model_validate(
        {"route_name": route_name, "target_kind": "agent", "target_name": "relay", **given}
    )


# -- the write ----------------------------------------------------------------


async def test_a_route_stores_its_connection_and_the_identity_of_its_account(routes, connections):
    connections.hold("c-1", account=f" {ACCOUNT} ")

    created = await _create(connection_id="c-1")

    assert (routes.rows["r"].connection_id, routes.rows["r"].our_identity) == ("c-1", ACCOUNT)
    assert created["route"]["our_identity"] == ACCOUNT


@pytest.mark.parametrize(
    ("channel", "fields", "refusal", "field"),
    [
        ("page", {"connection_id": "c-1"}, "a page route names no connection: page has no connector", "connection_id"),
        ("page", {}, "a page route needs an identity: set our_identity", "our_identity"),
        (
            "line",
            {"our_identity": ACCOUNT},
            "our_identity is written from the connection: give connection_id",
            "our_identity",
        ),
        (
            "line",
            {"our_identity": ACCOUNT, "connection_id": "c-1"},
            "our_identity is written from the connection: give connection_id",
            "our_identity",
        ),
        ("line", {}, "a line route needs a connection: set connection_id", "connection_id"),
        ("line", {"connection_id": "gone"}, "connection gone is not yours", "connection_id"),
        ("line", {"connection_id": "c-theirs"}, "connection c-theirs is not yours", "connection_id"),
        ("desk", {"connection_id": "c-1"}, "connection c-1 is not a desk connection", "connection_id"),
        ("line", {"connection_id": "c-nameless"}, "connection c-nameless has no account identity", "connection_id"),
    ],
)
async def test_a_write_refuses_a_body_that_names_its_account_wrongly(
    routes, connections, channel, fields, refusal, field
):
    connections.hold("c-1")
    connections.hold("c-theirs", owner="usr-2")
    connections.hold("c-nameless", account=None)

    with pytest.raises(BadRequestError) as caught:
        await _create(channel=channel, **fields)

    assert (str(caught.value), caught.value.status, caught.value.extra) == (refusal, 400, {"field": field})
    assert routes.rows == {}


async def test_a_shared_connection_of_another_is_taken_whatever_its_state(routes, connections):
    connections.hold("c-shared", owner="usr-2", shared=True, state="error")

    await _create(connection_id="c-shared")

    assert routes.rows["r"].our_identity == ACCOUNT


@pytest.mark.parametrize(
    ("channel", "fields", "field"),
    [("line", {"connection_id": "c-2"}, "connection_id"), ("page", {"our_identity": "p"}, "our_identity")],
)
async def test_an_account_another_route_answers_for_is_a_conflict(routes, connections, channel, fields, field):
    connections.hold("c-1")
    connections.hold("c-2")
    await _create("first", channel, **({"connection_id": "c-1"} if channel == "line" else fields))

    with pytest.raises(ConflictError) as caught:
        await _create("second", channel, **fields)

    account = ACCOUNT if channel == "line" else "p"
    assert (str(caught.value), caught.value.status) == (f"{account} is routed by first", 409)
    assert caught.value.extra == {"field": field}
    assert set(routes.rows) == {"first"}


@pytest.mark.parametrize(
    ("fields", "refusal", "extra"),
    [
        ({"our_identity": "\x1c"}, "invalid our_identity: address must be non-blank", {"field": "our_identity"}),
        ({"our_identity": "p", "start_expr": {"content": "marked"}}, "start_expr is refused: ", {}),
    ],
)
async def test_a_refusal_of_the_stored_row_names_a_field_only_where_it_is_the_account_s(
    routes, connections, fields, refusal, extra
):
    with pytest.raises(BadRequestError, match=f"^invalid conversation route: {refusal}") as caught:
        await _create(channel="page", **fields)

    assert caught.value.extra == extra
    assert routes.rows == {}


async def test_an_edit_takes_the_identity_anew_and_a_share_leaves_it(routes, connections):
    connections.hold("c-1")
    await _create(connection_id="c-1")
    connections.hold("c-1", account="+15550002222")

    await ops.share_conversation_route("r", "*")
    assert routes.rows["r"].our_identity == ACCOUNT

    await _create(connection_id="c-1")
    assert routes.rows["r"].our_identity == "+15550002222"


async def test_a_route_naming_a_connection_since_gone_keeps_its_account(routes, connections):
    connections.hold("c-1")
    connections.hold("c-2")
    await _create("first", connection_id="c-1")
    del connections.facts["c-1"]

    with pytest.raises(ConflictError, match=r"^\+15550001111 is routed by first$"):
        await _create("second", connection_id="c-2")


# -- the restore --------------------------------------------------------------


async def _restore(*rows: ChannelConversationRoute) -> Any:
    return await backup.import_conversation_routes({"routes": [row.model_dump(mode="json") for row in rows]})


async def test_a_restore_takes_the_identity_anew_from_the_connection(routes, connections):
    connections.hold("c-1", account="+15550002222")

    report = await _restore(_row())

    assert (report.created, report.errors) == (1, [])
    assert (routes.rows["r"].connection_id, routes.rows["r"].our_identity) == ("c-1", "+15550002222")


@pytest.mark.parametrize(
    ("row", "refusal"),
    [
        (_row(connection_id="gone"), "connection gone is not yours"),
        (_row(connection_id="c-theirs"), "connection c-theirs is not yours"),
        (_row(connection_id=None), "a line route needs a connection: set connection_id"),
        (_row(connection_id="c-2"), f"{ACCOUNT} is routed by standing"),
    ],
)
async def test_a_restore_reports_and_skips_a_row_the_write_refuses(routes, connections, row, refusal):
    connections.hold("c-1")
    connections.hold("c-2")
    connections.hold("c-theirs", owner="usr-2")
    await routes.put_route(_row("standing"))

    report = await _restore(row, _row("other", door="channel:page", connection_id=None, our_identity="p"))

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [f"route 'r': {refusal}"]
    assert set(routes.rows) == {"standing", "other"}


async def test_a_restored_route_of_an_unregistered_channel_is_written_as_it_stands(routes, connections):
    row = _row(door="channel:absent", connection_id="gone")

    assert (await _restore(row)).created == 1
    assert routes.rows["r"] == row


# -- the listing and the view --------------------------------------------------


async def test_the_listing_and_the_view_say_whether_the_owner_can_use_the_connection(routes, connections):
    connections.hold("c-1")
    await routes.put_route(_row("good"))
    await routes.put_route(_row("lost", connection_id="gone", our_identity="+15550003333"))
    await routes.put_route(_row("typed", door="channel:page", connection_id=None, our_identity="p"))

    listed = {item["route_name"]: item["connection"] for item in (await ops.list_conversation_routes())["items"]}

    assert listed == {
        "good": {"connection_id": "c-1", "account_identity": ACCOUNT, "refusal": None},
        "lost": {
            "connection_id": "gone",
            "account_identity": "+15550003333",
            "refusal": "connection gone does not exist (deleted)",
        },
        "typed": None,
    }
    for name, connection in listed.items():
        assert (await ops.get_conversation_route(name))["connection"] == connection


async def test_a_sharee_reads_the_account_and_nothing_of_the_connection(routes, connections, monkeypatch):
    set_execution_gate(monkeypatch, enable=True)
    connections.hold("c-1", owner="usr-1")
    await routes.put_route(_row(owner="usr-1", visibility="shared", shared_with="*"))

    async def _in_reach(_route: object, _act: object, *, name: str) -> None:
        return None

    monkeypatch.setitem(ops.get_conversation_route.__globals__, "check_act", _in_reach)
    with bound_caller_identity("usr-2"):
        theirs = (await ops.get_conversation_route("r"))["connection"]
    assert theirs == {"connection_id": "c-1", "account_identity": ACCOUNT}
    assert connections.resolved == []

    with bound_caller_identity("usr-1"):
        own = (await ops.get_conversation_route("r"))["connection"]
    assert own == {"connection_id": "c-1", "account_identity": ACCOUNT, "refusal": None}
    assert connections.resolved == [("c-1", "usr-1")]
