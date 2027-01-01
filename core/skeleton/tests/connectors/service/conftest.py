"""Shared harness for the connection-lifecycle tests: the real connection store over in-memory backends,
the ``harness`` fixture wiring it onto the connection_service modules, and the token-response /
flow-state / descriptor builders the operation tests reuse."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, MutableMapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal

import pytest
from fakeredis import aioredis
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorCardinality,
    ConnectorDescriptor,
    McpServerDescriptor,
    SubServiceDescriptor,
)
from tai42_contract.connectors.service import FlowOperation
from tai42_contract.connectors.store import ConnectionSlot, StoredConnection

from tai42_skeleton.connectors import connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import state
from tai42_skeleton.connectors.oauth.client import RevokeOutcome, TokenResponse
from tai42_skeleton.connectors.oauth.state import FlowState, OAuthFlowState
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service.connection_service import (
    disconnect,
    ending,
    letting_go,
    listing,
    making,
    ownership,
    patch,
    persist,
    replacement,
    revocation,
    settings,
    share,
    write_error,
)
from tai42_skeleton.connectors.service.connection_service import flow as flow_module
from tai42_skeleton.connectors.store import persistence
from tai42_skeleton.connectors.store.persistence import open_record, sealed_connection
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from ..._fakes.ownership_check import set_ownership_gate
from .._connections_pg import FakePg, FlakyRedis, wire_store
from ..conftest import (
    ACME_ISSUER,
    OWNER,
    VENDOR_CLIENT,
    form_way,
    installed,
    make_form_http_descriptor,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
)

REDIRECT = "https://app.example.com/oauth-bridge.html"
ORIGIN = "https://app.example.com"

#: The connection service's modules that take the connection lock.
LOCK_READERS = (
    disconnect,
    ending,
    making,
    ownership,
    patch,
    replacement,
    revocation,
    settings,
    share,
    write_error,
)
#: The connection service's modules, and the store's, that read the active token store.
STORE_READERS = (disconnect, letting_go, making, persist, replacement, revocation, share, persistence)


class Records(MutableMapping[str, ConnectionRecord]):
    """The connections the store holds, by id: read opened, and put in the table past the store."""

    def __init__(self, redis: FlakyRedis, pg: FakePg) -> None:
        self._redis = redis
        self._pg = pg

    def __getitem__(self, connection_id: str) -> ConnectionRecord:
        if connection_id not in self._pg.rows:
            raise KeyError(connection_id)
        return open_record(self._pg.held(connection_id))

    def __setitem__(self, connection_id: str, record: ConnectionRecord) -> None:
        self._pg.keep(sealed_connection(record))
        self.uncache()

    def __delitem__(self, connection_id: str) -> None:
        del self._pg.rows[connection_id]
        self.uncache()

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._pg.rows))

    def __len__(self) -> int:
        return len(self._pg.rows)

    def uncache(self) -> None:
        """Empty the cache: the table was written past the store."""
        self._redis.real = aioredis.FakeRedis()


class Blobs(MutableMapping[str, bytes]):
    """The sealed secrets the table holds, by connection id."""

    def __init__(self, pg: FakePg, records: Records) -> None:
        self._pg = pg
        self._records = records

    def __getitem__(self, connection_id: str) -> bytes:
        return self._pg.held(connection_id).blob

    def __setitem__(self, connection_id: str, blob: bytes) -> None:
        self._pg.rows[connection_id]["encrypted_blob"] = blob
        self._records.uncache()

    def __delitem__(self, connection_id: str) -> None:
        raise TypeError("a connection's row always holds its blob")

    def __iter__(self) -> Iterator[str]:
        return iter(self._records)

    def __len__(self) -> int:
        return len(self._records)


class RecordingStore(RedisPgConnectorTokenStore):
    """The store over its backends in memory; ``puts`` and ``deleted`` record what it was asked, in order."""

    def __init__(self, pg: FakePg, records: Records) -> None:
        super().__init__()
        self.pg = pg
        self.records = records
        self.puts: list[tuple[str, bool]] = []
        self.deleted: list[str] = []
        self.blobs = Blobs(pg, records)

    async def put(
        self, connection: StoredConnection, *, create_only: bool = False, expected_blob: bytes | None = None
    ) -> bool:
        committed = await super().put(connection, create_only=create_only, expected_blob=expected_blob)
        if committed:
            self.puts.append((connection.facts.connection_id, create_only))
        return committed

    async def delete(self, connection_id: str) -> None:
        self.deleted.append(connection_id)
        await super().delete(connection_id)

    async def delete_lapsed_slot_holder(self, slot: ConnectionSlot, *, claimant: str) -> StoredConnection | None:
        deleted = await super().delete_lapsed_slot_holder(slot, claimant=claimant)
        if deleted is not None:
            self.deleted.append(deleted.facts.connection_id)
        return deleted

    @property
    def slots(self) -> dict[tuple[str, str | None, str], str]:
        """The connection holding each slot, by connector, owner (none for a shared slot) and visibility."""
        held = [self.pg.held(cid).facts for cid in self.pg.rows]
        return {
            (facts.connector_id, None if facts.shared else facts.owner, facts.visibility): facts.connection_id
            for facts in held
            if facts.single
        }

    def lapse(self, connection_id: str) -> None:
        """End the connection's session a day ago."""
        self.pg.rows[connection_id]["session_expires_at"] = datetime.now(UTC) - timedelta(days=1)
        self.records.uncache()

    def lapsed(self, connection_id: str) -> bool:
        end = self.pg.held(connection_id).session_expires_at
        return end is not None and end <= datetime.now(UTC)


class ListingAdmin:
    """The admin facet's act listing: records each call as ``(titles, connection_id, principal)``."""

    def __init__(self, calls: list) -> None:
        self.calls = calls
        self.refused = False

    async def list_entries_with_connection(
        self, titles: list[str], connection_id: str, principal: str | None
    ) -> list[str]:
        self.calls.append((list(titles), connection_id, principal))
        return [] if self.refused else list(titles)


@pytest.fixture
def harness(monkeypatch, vendor_app):
    # The ownership rule as access control off has it: the completion's owner write reads no standing.
    set_ownership_gate(monkeypatch, enable=False)
    redis, pg = wire_store(monkeypatch)
    records = Records(redis, pg)
    connectors: dict[str, ConnectorDescriptor] = {
        "acme": make_oauth_descriptor(),
        "widgets": make_form_stdio_descriptor(),
        "httpsvc": make_form_http_descriptor(),
    }
    registry.reset_registry()
    for descriptor in connectors.values():
        registry.register_connector(installed(descriptor))
    store = RecordingStore(pg, records)
    flows: dict[str, FlowState] = {}
    events = {"revoked": [], "state_put": [], "broadcasts": [], "listings": []}

    for module in STORE_READERS:
        monkeypatch.setattr(module, "token_store", lambda: store)

    held_locks: set[tuple[asyncio.Task | None, str]] = set()

    @asynccontextmanager
    async def fake_lock(cid):
        # Never serialises two tasks, but the real lock is not re-entrant: a task's nested entry on an
        # id it holds waits out the lock's timeout.
        holder = (asyncio.current_task(), cid)
        if holder in held_locks:
            raise AssertionError(f"connection_lock({cid}) re-entered")
        held_locks.add(holder)
        try:
            yield
        finally:
            held_locks.discard(holder)

    for module in LOCK_READERS:
        monkeypatch.setattr(module, "connection_lock", fake_lock)

    async def fake_clear_cooldown(cid):
        return None

    monkeypatch.setattr(making, "clear_refresh_cooldown", fake_clear_cooldown)

    # The listing a connection's act runs: recorded, every entry listed (``ListingAdmin.refused`` lists none).
    listing_admin = ListingAdmin(events["listings"])
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(admin=listing_admin))

    # The fleet ops the lifecycle publishes (a connection act's bind of the entries it listed) are
    # recorded, not run.
    async def fake_broadcast(op, targets, apply, *, publish_on_local_failure=()):
        events["broadcasts"].append(
            {"op": op, "targets": targets, "publish_on_local_failure": publish_on_local_failure}
        )
        return {"op": op.op, "results": []}

    monkeypatch.setattr(listing, "broadcast", fake_broadcast)

    # OAuth state store: in-memory.
    async def fake_state_put(flow_state):
        flows[flow_state.flow_id] = flow_state
        events["state_put"].append(flow_state.flow_id)

    async def fake_state_get_delete(flow_id):
        return flows.pop(flow_id, None)

    monkeypatch.setattr(state, "put", fake_state_put)
    monkeypatch.setattr(state, "get_and_delete", fake_state_get_delete)

    with connection_steps.registrations_fresh():
        yield records, store, flows, events, connectors
    registry.reset_registry()


@pytest.fixture
def mounted(monkeypatch) -> list[SimpleNamespace]:
    """The live routes: one of the item ``acme`` and one of ``httpsvc``, each mounted at ``/p/<item>``."""
    routes = [
        SimpleNamespace(owner=SimpleNamespace(item_name=item), mount_base=f"/p/{item}") for item in ("acme", "httpsvc")
    ]
    monkeypatch.setattr(flow_module, "route_registry", SimpleNamespace(live_routes=lambda: routes))
    return routes


def hold_the_shared_slot(
    store: RecordingStore, records: Records, holder: ConnectionRecord, *, lapsed: bool = False
) -> None:
    """Store ``holder`` as the deployment's shared connection of its connector, its session lapsed where asked."""
    _hold_its_slot(store, records, holder, lapsed=lapsed)


def hold_the_private_slot(
    store: RecordingStore, records: Records, holder: ConnectionRecord, *, lapsed: bool = False
) -> None:
    """Store ``holder`` as its owner's private connection of its connector, its session lapsed where asked."""
    _hold_its_slot(store, records, holder, lapsed=lapsed)


def _hold_its_slot(store: RecordingStore, records: Records, holder: ConnectionRecord, *, lapsed: bool) -> None:
    records[holder.connection_id] = holder.rewritten({"single": True})
    if lapsed:
        store.lapse(holder.connection_id)


def recording_order(monkeypatch, store, outcome: Literal["success", "failed"] = "success") -> list[tuple[str, str]]:
    """Record the vendor revokes, the deletes and the puts in the order they happen."""
    order: list[tuple[str, str]] = []

    async def fake_revoke(*, descriptor, resolved, client, token):
        order.append(("revoke", token))
        return RevokeOutcome(outcome=outcome, http_status=200 if outcome == "success" else 500)

    real_delete, real_purge, real_put = store.delete, store.delete_lapsed_slot_holder, store.put

    async def delete(connection_id):
        order.append(("delete", connection_id))
        await real_delete(connection_id)

    async def purge(slot, *, claimant):
        deleted = await real_purge(slot, claimant=claimant)
        if deleted is not None:
            order.append(("delete", deleted.facts.connection_id))
        return deleted

    async def put(connection, **kwargs):
        order.append(("put", connection.facts.connection_id))
        return await real_put(connection, **kwargs)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    monkeypatch.setattr(store, "delete", delete)
    monkeypatch.setattr(store, "delete_lapsed_slot_holder", purge)
    monkeypatch.setattr(store, "put", put)
    return order


PURGE_LOGGER = "tai42_skeleton.connectors.service.connection_service.letting_go"


def assert_one_purge_warning(caplog, connection_id: str, connector_id: str, outcome: str) -> None:
    """The purge logged one WARNING, naming the lapsed connection, its connector and its revoke's outcome."""
    lines = [r for r in caplog.records if r.name == PURGE_LOGGER]
    assert [r.levelno for r in lines] == [logging.WARNING]
    message = lines[0].getMessage()
    assert connection_id in message
    assert connector_id in message
    assert f"its grant at the vendor: {outcome};" in message


def two_way_descriptor() -> ConnectorDescriptor:
    """``acme`` with a second, ``form`` way of one secret field beside its ``oauth`` way."""
    oauth = make_oauth_descriptor()
    token = form_way([ConfigFieldSpec(key="token", label="Token", target="header", secret=True)], way_id="token")
    return oauth.model_copy(update={"ways": [*oauth.ways, token]})


def without_its_sign_in() -> ConnectorDescriptor:
    """``acme`` once it offers its ``form`` way alone, its ``oauth`` way gone."""
    descriptor = two_way_descriptor()
    return descriptor.model_copy(update={"ways": [way for way in descriptor.ways if way.id == "token"]})


def install_in_place(descriptor: ConnectorDescriptor, *, cardinality: ConnectorCardinality = "one") -> None:
    """Install ``descriptor`` in place of the installed connector of its id, the others kept."""
    kept = [
        installed(entry.descriptor, item=entry.source.item, cardinality=entry.cardinality)
        for entry in registry.list_connectors()
        if isinstance(entry.source, registry.MarketplaceSource) and entry.descriptor.id != descriptor.id
    ]
    registry.reset_registry()
    for connector in [*kept, installed(descriptor, cardinality=cardinality)]:
        registry.register_connector(connector)


def _token_response(
    *,
    access_token: str = "at",
    refresh_token: str | None = "rt",
    expires_at: datetime | None = None,
    granted_scopes: list[str] | None = None,
    raw: dict | None = None,
) -> TokenResponse:
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at if expires_at is not None else datetime.now(UTC) + timedelta(hours=1),
        granted_scopes=granted_scopes if granted_scopes is not None else ["mail.read", "mail.send"],
        raw=raw if raw is not None else {},
    )


def _flow(operation=FlowOperation.CONNECT, reconnect_cid=None, redirect_uri=REDIRECT):
    return OAuthFlowState(
        flow_id="ffffffff-ffff-4fff-8fff-ffffffffffff",
        connector_id="acme",
        owner=OWNER,
        way="signin",
        requested_scopes=["mail.read", "mail.send"],
        enabled_sub_services=["mail"],
        pkce_verifier="verifier",
        return_url="/connections",
        redirect_uri=redirect_uri,
        operation=operation,
        reconnect_connection_id=reconnect_cid,
        issuer=ACME_ISSUER,
        client_id=VENDOR_CLIENT.client_id,
    )


@asynccontextmanager
async def _depth_lock(depth: dict[str, int], cid):
    depth["n"] += 1
    try:
        yield
    finally:
        depth["n"] -= 1


def form_multi_descriptor() -> ConnectorDescriptor:
    """A connector with one field-less ``form`` way and two http sub-services, one declaring scopes."""
    return ConnectorDescriptor(
        id="formmulti",
        category="data",
        ways=[form_way([])],
        sub_services={
            "main": SubServiceDescriptor(
                id="main",
                display_name="Main",
                mcp_server=McpServerDescriptor(type="http", url="https://formmulti.test/mcp/main"),
            ),
            "extra": SubServiceDescriptor(
                id="extra",
                display_name="Extra",
                scopes=["extra.scope"],
                mcp_server=McpServerDescriptor(type="http", url="https://formmulti.test/mcp/extra"),
            ),
        },
    )
