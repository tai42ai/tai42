"""Shared harness for the connection-lifecycle tests: the in-memory store fake, the ``harness``
fixture wiring it onto the connection_service package, and the token-response / flow-state /
descriptor builders the operation tests reuse."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal

import pytest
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
from tai42_contract.connectors.store import ConnectionSlot, ConnectionSlotTakenError, LiveConnection, SlotHolder

import tai42_skeleton.connectors.service.connection_service as cs
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.oauth.client import RevokeOutcome, TokenResponse
from tai42_skeleton.connectors.oauth.state import OAuthFlowState
from tai42_skeleton.connectors.providers import registry

from ..._fakes.ownership_check import set_ownership_gate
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


def _blob_for(cid: str) -> bytes:
    return f"blob:{cid}".encode()


def _slot_key(slot: ConnectionSlot) -> tuple[str, str | None, str]:
    return (slot.connector_id, slot.owner if slot.visibility == "private" else None, slot.visibility)


class _FakeStore:
    """Record-keyed fake with real compare-and-set and slot semantics on ``put``.

    A committed ``put`` decrypts its blob into ``records``, so the load path reads what was written.

    ``blobs`` tracks the currently-stored ciphertext per connection; a put with ``expected_blob``
    commits only when it matches. ``slots`` models the store's two partial unique indexes over a
    ``single`` slot: a write whose slot another connection holds raises :class:`ConnectionSlotTakenError`.
    """

    def __init__(self, records) -> None:
        self.records = records
        self.blobs: dict[str, bytes] = {}
        self.slots: dict[tuple[str, str | None, str], str] = {}
        self.puts: list = []
        self.deleted: list = []
        self.usable_reads: list[tuple[str, str]] = []
        # Connection ids whose session has lapsed: a default (serving) load reads
        # them as missing, only an include_expired cleanup load sees them.
        self.expired: set[str] = set()

    async def put(
        self,
        connection_id,
        blob,
        *,
        create_only=False,
        expected_blob=None,
        session_expires_at=None,
        slot=None,
    ):
        if expected_blob is not None and self.blobs.get(connection_id, _blob_for(connection_id)) != expected_blob:
            return False
        if slot is not None:
            # A refused write changes nothing: the held slot is checked before the record's own slot moves.
            if slot.single and self.slots.get(_slot_key(slot), connection_id) != connection_id:
                raise ConnectionSlotTakenError(slot)
            for key, holder in list(self.slots.items()):
                if holder == connection_id:
                    del self.slots[key]
            if slot.single:
                self.slots[_slot_key(slot)] = connection_id
        self.puts.append((connection_id, create_only))
        # A write resets the record's session, as the real store's ``session_expires_at`` does.
        self.expired.discard(connection_id)
        self.blobs[connection_id] = blob
        self.records[connection_id] = ConnectionRecord.model_validate_json(crypto.decrypt(blob, aad=connection_id))
        return True

    async def delete(self, connection_id):
        self.deleted.append(connection_id)
        self.blobs.pop(connection_id, None)
        # The record dict backs the fake load path too, so a delete makes a
        # subsequent load raise ConnectionNotFoundError (mirrors the real store).
        self.records.pop(connection_id, None)
        for key, holder in list(self.slots.items()):
            if holder == connection_id:
                del self.slots[key]

    async def slot_holder(self, slot):
        holder = self.slots.get(_slot_key(slot))
        return None if holder is None else SlotHolder(connection_id=holder, lapsed=holder in self.expired)

    async def usable_connections(self, connector_id, principal):
        self.usable_reads.append((connector_id, principal))
        held = set(self.slots.values())
        return [
            LiveConnection(
                connection_id=cid,
                owner=record.owner,
                visibility=record.visibility,
                single=cid in held,
                blob=self.blobs.get(cid, _blob_for(cid)),
            )
            for cid, record in sorted(self.records.items())
            if cid not in self.expired
            and record.connector_id == connector_id
            and (record.shared or record.owner == principal)
        ]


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
    records: dict[str, ConnectionRecord] = {}
    connectors: dict[str, ConnectorDescriptor] = {
        "acme": make_oauth_descriptor(),
        "widgets": make_form_stdio_descriptor(),
        "httpsvc": make_form_http_descriptor(),
    }
    registry.reset_registry()
    for descriptor in connectors.values():
        registry.register_connector(installed(descriptor))
    store = _FakeStore(records)
    flows: dict[str, OAuthFlowState] = {}
    events = {"revoked": [], "state_put": [], "broadcasts": [], "listings": []}

    monkeypatch.setattr(cs, "token_store", lambda: store)

    async def fake_load(cid, *, include_expired=False):
        if cid not in records or (cid in store.expired and not include_expired):
            from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError

            raise ConnectionNotFoundError(cid)
        return records[cid]

    async def fake_load_with_blob(cid, *, include_expired=False):
        return await fake_load(cid, include_expired=include_expired), store.blobs.get(cid, _blob_for(cid))

    monkeypatch.setattr(cs, "load_record", fake_load)
    monkeypatch.setattr(cs, "load_record_with_blob", fake_load_with_blob)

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

    monkeypatch.setattr(cs, "connection_lock", fake_lock)

    async def fake_clear_cooldown(cid):
        return None

    monkeypatch.setattr(cs, "clear_refresh_cooldown", fake_clear_cooldown)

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

    monkeypatch.setattr(cs, "broadcast", fake_broadcast)

    # OAuth state store: in-memory.
    async def fake_state_put(flow_state):
        flows[flow_state.flow_id] = flow_state
        events["state_put"].append(flow_state.flow_id)

    async def fake_state_get_delete(flow_id):
        return flows.pop(flow_id, None)

    monkeypatch.setattr(cs.state, "put", fake_state_put)
    monkeypatch.setattr(cs.state, "get_and_delete", fake_state_get_delete)

    yield cs, records, store, flows, events, connectors
    registry.reset_registry()


def hold_the_shared_slot(store, records, holder: ConnectionRecord, *, lapsed: bool = False) -> None:
    """Store ``holder`` as the deployment's shared connection of its connector, its session lapsed where asked."""
    records[holder.connection_id] = holder
    store.slots[(holder.connector_id, None, "shared")] = holder.connection_id
    if lapsed:
        store.expired.add(holder.connection_id)


def hold_the_private_slot(store, records, holder: ConnectionRecord, *, lapsed: bool = False) -> None:
    """Store ``holder`` as its owner's private connection of its connector, its session lapsed where asked."""
    records[holder.connection_id] = holder
    store.slots[(holder.connector_id, holder.owner, "private")] = holder.connection_id
    if lapsed:
        store.expired.add(holder.connection_id)


def recording_order(monkeypatch, store, outcome: Literal["success", "failed"] = "success") -> list[tuple[str, str]]:
    """Record the vendor revokes, the deletes and the puts in the order they happen."""
    order: list[tuple[str, str]] = []

    async def fake_revoke(*, descriptor, resolved, client, token):
        order.append(("revoke", token))
        return RevokeOutcome(outcome=outcome, http_status=200 if outcome == "success" else 500)

    real_delete, real_put = store.delete, store.put

    async def delete(connection_id):
        order.append(("delete", connection_id))
        await real_delete(connection_id)

    async def put(connection_id, blob, **kwargs):
        order.append(("put", connection_id))
        return await real_put(connection_id, blob, **kwargs)

    monkeypatch.setattr(oauth_client, "revoke", fake_revoke)
    monkeypatch.setattr(store, "delete", delete)
    monkeypatch.setattr(store, "put", put)
    return order


PURGE_LOGGER = "tai42_skeleton.connectors.service.connection_service.disconnect"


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


def install_in_place(descriptor: ConnectorDescriptor, *, cardinality: ConnectorCardinality = "one") -> None:
    """Install ``descriptor`` in place of the installed connector of its id, the others kept."""
    kept = [entry for entry in registry.list_connectors() if entry.connector.id != descriptor.id]
    registry.reset_registry()
    for entry in [*kept, installed(descriptor, cardinality=cardinality)]:
        registry.register_connector(entry)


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
