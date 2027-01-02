"""Op-level oracles for the connection operations: the listing's views, the reads' 404s, the store-off refusal, and
the service refusals' mapping."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping

import pytest
from tai42_contract.connectors.errors import (
    ConnectionRefusedByResolverError,
    ConnectionSealMismatchError,
    ConnectorClientRequiredError,
    ConnectorOutOfReachError,
)
from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.steps import StepRefusal
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import client_ctx_by_class
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth.authorization import NoOAuthWayError
from tai42_skeleton.connectors.oauth.client import RedirectUriNotAllowedError
from tai42_skeleton.connectors.oauth.crypto import (
    ConnectorBlobUnreadableError,
    ConnectorEncryptionConfigError,
    ConnectorStateKeyConfigError,
)
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import locks
from tai42_skeleton.connectors.service.connection_service.making import StepRefusedError
from tai42_skeleton.connectors.service.connection_service.persist import ConcurrentConnectionUpdateError
from tai42_skeleton.connectors.store.client_store import ConnectorStoreNotConfiguredError
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, open_record
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.operations import connections as conn_ops
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.ownership import check as check_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_connections import hold_connections
from ..access_control.conftest import FakeAccessControlPg, install_access_control_on
from ..connectors._connections_pg import hold_older_entry, wire_store
from ..connectors.conftest import (
    CID,
    CID2,
    OWNER,
    TEST_KEK_B64,
    form_way,
    installed,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)


@pytest.fixture(autouse=True)
def _installed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()
    # Access control off: the deployment's own principal owns every record.
    set_ownership_gate(monkeypatch, enable=False)
    registry.reset_registry()
    oauth = make_oauth_descriptor()
    token = form_way([ConfigFieldSpec(key="api_key", label="Key", target="header", secret=True)], way_id="token")
    registry.register_connector(installed(oauth.model_copy(update={"ways": [*oauth.ways, token]})))
    registry.register_connector(installed(make_form_stdio_descriptor(), item="widgets_item", cardinality="many"))
    yield
    registry.reset_registry()


async def test_the_listing_answers_each_reached_record_with_its_way(monkeypatch: pytest.MonkeyPatch) -> None:
    hold_connections(
        monkeypatch, make_oauth_record(), make_form_record(connection_id=CID2, visibility="shared", single=None)
    )
    listing = await conn_ops.list_connections()
    assert [(item["connection_id"], item["way"], item["visibility"]) for item in listing["items"]] == [
        (CID, "signin", "private"),
        (CID2, "key", "shared"),
    ]
    assert not {"access_token", "refresh_token", "config_values"} & set(listing["items"][0])


async def test_a_view_shows_the_connection_s_own_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    hold_connections(monkeypatch, make_oauth_record().rewritten({"settings": {"max_items": 5}}))
    listing = await conn_ops.list_connections()
    assert listing["items"][0]["settings"] == {"max_items": 5}


@pytest.mark.parametrize("single", [True, False, None], ids=["held", "beside", "many"])
async def test_a_view_says_whether_its_record_holds_its_slot(
    monkeypatch: pytest.MonkeyPatch, single: bool | None
) -> None:
    async def _none_unreachable(facts):
        return []

    hold_connections(monkeypatch, make_oauth_record(single=single))
    monkeypatch.setattr(conn_ops, "_probe_unreachable", _none_unreachable)
    listing = await conn_ops.list_connections()
    view = await conn_ops.get_connection(CID)
    assert [view["holds_slot"], listing["items"][0]["holds_slot"]] == [single, single]


@pytest.fixture
def through(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``acme`` is in its owner's reach alone, and a thing shared with ``bob`` leads to it; whose things were read."""
    read: list[str] = []

    async def reached(principal: str | None) -> dict[str, registry.ConnectorEntry]:
        entries = {each.descriptor.id: each for each in registry.list_connectors()}
        return {each: entry for each, entry in entries.items() if each != "acme" or principal == OWNER}

    async def through_things(principal: str, connectors: Mapping[str, registry.ConnectorEntry]) -> set[str]:
        read.append(principal)
        return set(connectors) if principal == "bob" else set()

    async def role_reads(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags)

    async def none_unreachable(_facts: ConnectionFacts) -> list[str]:
        return []

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", role_reads)
    monkeypatch.setattr(
        registry,
        "everyones_connectors",
        lambda: {each.descriptor.id: each for each in registry.list_connectors() if each.descriptor.id != "acme"},
    )
    monkeypatch.setattr(registry, "connectors_in_reach", reached)
    monkeypatch.setattr(registry, "connectors_usable", reached)
    monkeypatch.setattr(registry, "_connectors_through_things", through_things)
    monkeypatch.setattr(conn_ops, "_probe_unreachable", none_unreachable)
    access_control = FakeAccessControlPg()
    access_control.add_principal(OWNER)
    install_access_control_on(monkeypatch, access_control)
    return read


async def test_a_connection_shared_with_everyone_is_read_by_one_its_connector_is_connectable_for(
    monkeypatch: pytest.MonkeyPatch, through: list[str]
) -> None:
    hold_connections(monkeypatch, make_oauth_record(visibility="shared"))
    with bound_caller_identity("bob"):
        listing = await conn_ops.list_connections()
        assert through == ["bob"]
        view = await conn_ops.get_connection(CID)
    assert through == ["bob", "bob"]
    assert [item["connection_id"] for item in listing["items"]] == [view["connection_id"]] == [CID]
    assert (listing["unhealthy"], listing["items"][0]["unavailable"], view["unavailable"]) == (0, None, None)


async def test_a_connection_shared_with_everyone_is_not_there_for_one_nothing_leads_to_its_connector(
    monkeypatch: pytest.MonkeyPatch, through: list[str]
) -> None:
    hold_connections(monkeypatch, make_oauth_record(visibility="shared"))
    with bound_caller_identity("carol"):
        listing = await conn_ops.list_connections()
        with pytest.raises(RecordOutOfReachError):
            await conn_ops.get_connection(CID)
    assert (listing["items"], listing["total"]) == ([], 0)


async def test_an_own_connection_of_a_connector_nothing_leads_to_is_listed_unavailable(
    monkeypatch: pytest.MonkeyPatch, through: list[str]
) -> None:
    hold_connections(monkeypatch, make_oauth_record().model_copy(update={"owner": "carol"}))
    with bound_caller_identity("carol"):
        listing = await conn_ops.list_connections()
    assert [item["unavailable"] for item in listing["items"]] == ["connector acme is not yours or does not exist"]
    assert (listing["unhealthy"], through) == (1, ["carol"])


async def test_no_thing_is_read_where_no_connector_is_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, through: list[str]
) -> None:
    hold_connections(monkeypatch, make_oauth_record(visibility="shared"))
    with bound_caller_identity(OWNER):
        assert (await conn_ops.list_connections())["total"] == 1
        await conn_ops.get_connection(CID)
    assert through == []


@pytest.mark.parametrize("state", ["healthy", "nope"])
async def test_the_listing_refuses_a_state_that_is_not_one(state) -> None:
    with pytest.raises(BadRequestError):
        await conn_ops.list_connections(state=state)


async def test_a_missing_connection_is_a_404_on_every_read_and_act(monkeypatch: pytest.MonkeyPatch) -> None:
    hold_connections(monkeypatch)
    for call in (
        conn_ops.get_connection(CID),
        conn_ops.reconnect(CID, origin="https://app.example.com"),
        conn_ops.confirm_ask(CID, "a1"),
        conn_ops.patch_sub_services(CID, ["mail"], origin="https://app.example.com"),
        conn_ops.set_connection_settings(CID, {}),
        conn_ops.share_connection(CID, "*"),
        conn_ops.unshare_connection(CID),
        conn_ops.disconnect(CID),
    ):
        with pytest.raises(NotFoundError, match="connection not found"):
            await call


@pytest.mark.parametrize(
    "act",
    [
        lambda: conn_ops.reconnect(CID, origin="https://app.example.com", fields={"api_key": "k2"}),
        lambda: conn_ops.patch_sub_services(CID, ["search"], origin="https://app.example.com"),
        lambda: conn_ops.set_connection_settings(CID, {}),
        lambda: conn_ops.share_connection(CID, "*"),
        lambda: conn_ops.disconnect(CID),
    ],
    ids=["reconnect", "sub-services", "settings", "share", "disconnect"],
)
async def test_an_act_is_refused_to_the_owner_the_row_has_no_more(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[object]]
) -> None:
    monkeypatch.setenv("CONNECTORS_KEK", TEST_KEK_B64)
    access_control = FakeAccessControlPg()
    access_control.add_principal(OWNER)
    access_control.add_principal("user:bob")
    install_access_control_on(monkeypatch, access_control)
    redis, pg = wire_store(monkeypatch)
    monkeypatch.setattr(locks, "client_ctx", client_ctx_by_class({RedisClient: redis}))
    record = make_form_record(single=None)
    row = record.rewritten({"owner": "user:bob"})
    await hold_older_entry(pg, RedisPgConnectorTokenStore(), record, row)
    with bound_caller_identity(OWNER, is_admin=True), pytest.raises(RecordOutOfReachError):
        await act()
    assert open_record(pg.held(CID)) == row


async def test_a_connect_refuses_with_the_store_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    reset_all_settings()
    with pytest.raises(NotSupportedError) as info:
        await conn_ops.start_connect("acme", "signin", origin="https://app.example.com")
    assert info.value.extra["code"] == "connectors-not-configured"
    assert info.value.message.startswith("the connector store is not configured")


@pytest.mark.parametrize(
    ("raised", "expected", "extra"),
    [
        (ValueError("api_key is required"), BadRequestError, None),
        (StepRefusedError("Acme", StepRefusal("the key was refused")), BadRequestError, None),
        (RedirectUriNotAllowedError("the origin is off the list"), BadRequestError, None),
        (ConnectionRefusedByResolverError(f"connection {CID} is not yours"), BadRequestError, None),
        (NoOAuthWayError("acme"), BadRequestError, None),
        (ConnectorOutOfReachError("acme"), NotFoundError, None),
        (ConnectionConflictError("you already have a connection for acme"), ConflictError, None),
        (ConcurrentConnectionUpdateError(CID), ConflictError, None),
        (ConnectorBlobUnreadableError("no key opens this blob"), ConflictError, None),
        (ConnectionSealMismatchError(CID), ConflictError, None),
        (
            ConnectorClientRequiredError("acme", issuer="https://as.example.com", who="an administrator"),
            NotSupportedError,
            {"code": "connector-client-credentials-required", "connector_id": "acme"},
        ),
        (
            ConnectorEncryptionConfigError("CONNECTORS_KEK is not set"),
            NotSupportedError,
            {"code": "connectors-kek-misconfigured"},
        ),
        (
            ConnectorStateKeyConfigError("CONNECTORS_STATE_HMAC_KEY is not set"),
            NotSupportedError,
            {"code": "connectors-state-key-misconfigured"},
        ),
        (ConnectorStoreNotConfiguredError("no database"), NotSupportedError, {"code": "connectors-not-configured"}),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
def test_a_service_refusal_maps_to_its_status(raised, expected, extra) -> None:
    with pytest.raises(expected) as info, conn_ops.service_refusals():
        raise raised
    assert info.value.message == str(raised)
    assert (info.value.extra or None) == extra


def test_a_connection_gone_under_an_act_is_the_same_404_as_an_absent_one() -> None:
    with pytest.raises(NotFoundError) as info, conn_ops.service_refusals():
        raise ConnectionNotFoundError(CID)
    assert info.value.message == "connection not found"
