"""Store-level connector backup: categories + connections SQL round-trips.

Postgres is faked at the kit ``client_ctx`` seam (stateful in-memory models of
the tables); no real database is touched.
"""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.backup import BackupSectionReport
from tai42_contract.connectors.models import ConnectionGrant
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.postgres_testing import Query, statement_text
from tai42_kit.clients.testing import client_ctx_by_class
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.connectors.store.backup as store_backup
import tai42_skeleton.connectors.store.client_store as client_store
from tai42_skeleton.backup.registry import BackupMode
from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.oauth.crypto import ConnectorBlobUnreadableError
from tai42_skeleton.connectors.store.backup import (
    export_connector_categories,
    export_connector_connections,
    export_connector_oauth_clients,
    import_connector_categories,
    import_connector_connections,
    import_connector_oauth_clients,
)
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from ._connections_pg import FakePg, FlakyRedis, _violation, stored, wire_store
from .client_store_fake import FakeClientStore
from .conftest import CID, CID2

# Default creation time stamped on a fake row that was seeded without an explicit
# one, so the created_at-bearing export SELECTs always have a value to serialize.
_DEFAULT_CREATED_AT = datetime(2020, 1, 1, tzinfo=UTC)


class _FakeCursor:
    def __init__(self, pg: _FakePg) -> None:
        self._pg = pg
        self._result_all: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, query: Query, params=()):
        norm = " ".join(statement_text(query).split())
        self._pg.executed.append(norm)
        self._result_all = []
        pg = self._pg
        if norm.startswith("SELECT id, display_name, sort_order"):
            self._result_all = [
                (c["id"], c["display_name"], c["sort_order"], c.get("created_at", _DEFAULT_CREATED_AT))
                for c in sorted(pg.categories.values(), key=lambda c: (c["sort_order"], c["id"]))
            ]
        elif norm == "SELECT id FROM connector_category":
            self._result_all = [(k,) for k in pg.categories]
        elif norm.startswith("INSERT INTO connector_category"):
            cid, display_name, sort_order, created_at = params
            pg.categories[cid] = {
                "id": cid,
                "display_name": display_name,
                "sort_order": sort_order,
                "created_at": created_at,
            }
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")

    async def fetchall(self):
        return self._result_all


class _FakeConn:
    def __init__(self, pg: _FakePg) -> None:
        self._pg = pg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self):
        return _FakeCursor(self._pg)


class _FakePg:
    """The ``connector_category`` table."""

    def __init__(self) -> None:
        self.categories: dict[str, dict] = {}
        self.executed: list[str] = []

    def connection(self):
        return _FakeConn(self)


@pytest.fixture
def pg(monkeypatch):
    fake = _FakePg()
    monkeypatch.setattr(store_backup, "client_ctx", client_ctx_by_class({PostgresClient: fake}))
    return fake


@pytest.fixture
def connections(monkeypatch) -> tuple[FlakyRedis, FakePg]:
    return wire_store(monkeypatch)


# -- connector_category ------------------------------------------------------


async def test_categories_round_trip(pg):
    pg.categories["data"] = {"id": "data", "display_name": "Data", "sort_order": 4}
    pg.categories["other"] = {"id": "other", "display_name": "Other", "sort_order": 1000}

    payload = await export_connector_categories()
    assert {c["id"] for c in payload["categories"]} == {"data", "other"}

    pg.categories.clear()
    report = await import_connector_categories(payload)
    assert report == BackupSectionReport(created=2, updated=0, skipped=0, details={"skipped_existing": 0})
    assert pg.categories["data"]["display_name"] == "Data"
    assert pg.categories["other"]["sort_order"] == 1000


async def test_categories_reimport_is_idempotent_updates(pg):
    pg.categories["data"] = {"id": "data", "display_name": "Data", "sort_order": 4}
    payload = await export_connector_categories()

    pg.categories.clear()
    first = await import_connector_categories(payload)
    assert first == BackupSectionReport(created=1, updated=0, skipped=0, details={"skipped_existing": 0})

    # Re-import over the now-populated table under overwrite: the row is an update.
    second = await import_connector_categories(payload, "overwrite")
    assert second == BackupSectionReport(created=0, updated=1, skipped=0, details={"skipped_existing": 0})

    # Re-import over the same table under skip (the default): the row is left as it
    # stands, counted as a clean skip rather than an update.
    third = await import_connector_categories(payload)
    assert third == BackupSectionReport(created=0, updated=0, skipped=0, details={"skipped_existing": 1})


async def test_categories_created_at_preserved_on_restore(pg):
    """The original ``created_at`` survives a restore into a fresh table — it is
    not reset to the restore time."""
    seeded = datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC)
    pg.categories["data"] = {"id": "data", "display_name": "Data", "sort_order": 1, "created_at": seeded}
    payload = await export_connector_categories()

    pg.categories.clear()
    await import_connector_categories(payload)

    assert pg.categories["data"]["created_at"] == seeded


# -- connector_connections ---------------------------------------------------


def _entry(connection: StoredConnection) -> dict[str, Any]:
    """The backup entry of ``connection``."""
    return {
        **connection.facts.model_dump(mode="json"),
        "session_expires_at": None
        if connection.session_expires_at is None
        else connection.session_expires_at.isoformat(),
        "encrypted_blob_b64": base64.b64encode(connection.blob).decode("ascii"),
    }


async def test_connections_come_back_whole(connections):
    _, table = connections
    ends = datetime(2100, 6, 1, tzinfo=UTC)
    whole = stored(
        CID,
        crypto.encrypt(b"secret-token", aad=CID),
        ends,
        visibility="shared",
        account_identity="acc-1",
        details={"email": "alice@acme.test"},
        settings={"max_items": 5, "group": {"names": ["a", "b"]}},
        enabled_sub_services=["mail"],
        granted_scopes=["mail.read"],
        access_token_expires_at=ends,
        grant=ConnectionGrant(issuer="https://id.acme.test", client_id="c-1"),
        transferred_by="user:bob",
        transferred_at=ends,
    )
    bare = stored(CID2, b"", single=None, state="revoked", state_text="Acme was changed")
    table.keep(whole, bare)

    payload = await export_connector_connections()

    # The secrets are base64 of the exact stored bytes, never decrypted.
    assert payload == [_entry(whole), _entry(bare)]
    table.rows.clear()
    report = await import_connector_connections(json.loads(json.dumps(payload)))
    assert report == BackupSectionReport(created=2, updated=0, skipped=0, details={"skipped_existing": 0})
    assert (table.held(CID), table.held(CID2)) == (whole, bare)


async def test_restored_blob_undecryptable_under_wrong_kek_raises(connections, monkeypatch):
    """A restore under a DIFFERENT CONNECTORS_KEK yields intact-but-dead
    ciphertext: decrypt fails LOUDLY (an unreadable blob), never a silent skip."""
    _, table = connections
    await import_connector_connections([_entry(stored(CID, crypto.encrypt(b"secret-token", aad=CID)))])
    restored = table.held(CID).blob

    # Same KEK still decrypts the restored ciphertext.
    assert crypto.decrypt(restored, aad=CID) == b"secret-token"

    # Swap in a different 32-byte KEK; the restored ciphertext no longer decrypts.
    other_kek = base64.b64encode(bytes(range(100, 132))).decode("ascii")
    monkeypatch.setenv("CONNECTORS_KEK", other_kek)
    reset_all_settings()
    with pytest.raises(ConnectorBlobUnreadableError):
        crypto.decrypt(restored, aad=CID)


@pytest.mark.parametrize(
    ("facts", "refusal"),
    [
        ({}, "connector 'acme' already holds a private connection of 'user:alice'"),
        ({"visibility": "shared"}, "connector 'acme' already holds a shared connection"),
        ({"single": None, "account_identity": "acc-1"}, "acc-1 is already connected"),
    ],
)
async def test_a_claim_another_connection_holds_is_reported_while_the_rest_restore(connections, facts, refusal):
    _, table = connections
    held = stored(CID, **facts)
    table.keep(held)
    other = stored("33333333-3333-4333-8333-333333333333", owner="user:bob")

    report = await import_connector_connections([_entry(stored(CID2, b"clash", **facts)), _entry(other)])

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [f"connection '{CID2}': {refusal}"]
    assert table.held(other.facts.connection_id) == other
    assert (CID2 in table.rows, table.held(CID)) == (False, held)


async def test_connections_reimport_counts_updates(connections):
    _, table = connections
    table.keep(stored(CID))
    payload = await export_connector_connections()

    # Re-import over the existing row under overwrite: it's an update, not a create.
    report = await import_connector_connections(payload, "overwrite")
    assert report == BackupSectionReport(created=0, updated=1, skipped=0, details={"skipped_existing": 0})


async def test_connections_reimport_under_skip_leaves_existing(connections):
    """Under ``skip`` (the default) an already-present connection is left as it stands, its cache
    entry too — counted as a clean skip, never written again."""
    redis, table = connections
    kept = stored(CID, b"kept")
    await RedisPgConnectorTokenStore().put(kept, create_only=True)
    entry, version = await redis.entry(CID), table.version(CID)

    report = await import_connector_connections([_entry(stored(CID, b"backed-up"))])

    assert report == BackupSectionReport(created=0, updated=0, skipped=0, details={"skipped_existing": 1})
    assert (table.held(CID), table.version(CID), await redis.entry(CID)) == (kept, version, entry)


async def test_restored_credentials_are_served_and_refreshed(connections):
    """A restore into a running deployment is what the next read serves, over the entry cached
    before it, and the refresh that follows is kept."""
    store = RedisPgConnectorTokenStore()
    restored = stored(CID, b"backed-up")
    await store.put(replace(restored, blob=b"before"), create_only=True)

    await import_connector_connections([_entry(restored)], "overwrite")
    assert await store.get(CID) == restored

    refreshed = replace(restored, blob=b"refreshed")
    assert await store.put(refreshed, expected_blob=b"backed-up") is True
    assert await store.get(CID) == refreshed


async def test_import_takes_a_lapsed_connection_out_of_the_cache(connections):
    lapsed = stored(CID, b"lapsed", datetime(2000, 1, 1, tzinfo=UTC))
    store = RedisPgConnectorTokenStore()
    await store.put(stored(CID, b"before"), create_only=True)

    await import_connector_connections([_entry(lapsed)], "overwrite")

    assert await store.get(CID) is None
    assert await store.get(CID, include_expired=True) == lapsed


async def test_import_cache_write_back_failure_raises_after_the_commit(connections):
    """A Redis failure during the write-back raises — the durable restore already stands."""
    redis, table = connections
    redis.down = {"eval"}
    connection = stored(CID)
    with pytest.raises(ConnectionError, match="redis eval is down"):
        await import_connector_connections([_entry(connection)])
    assert table.held(CID) == connection


async def test_another_unique_violation_aborts_the_section(connections, monkeypatch):
    """A violation of an index that is no claim is a fault, never hidden as one row's refusal."""
    _, table = connections

    def _violates(new: dict[str, Any]) -> None:
        raise _violation("connector_connections_pkey")

    monkeypatch.setattr(table, "check_indexes", _violates)
    with pytest.raises(UniqueViolation):
        await import_connector_connections([_entry(stored(CID))])


# -- connector_oauth_clients (through the client store's own methods) ------------------------


async def test_client_rows_export_their_sealed_blob_verbatim(client_store_fake: FakeClientStore):
    row = client_store_fake.add_row(
        connector_id="remote",
        issuer="https://as.example.com",
        client_id="dyn",
        source="dynamic",
        client_secret="never-exported-in-clear",
        redirect_uri="https://app.example.com/oauth-bridge.html",
        secret_expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        dead=True,
    )
    (entry,) = await export_connector_oauth_clients()
    assert entry == {
        "client_row_id": row.client_row_id,
        "connector_id": "remote",
        "issuer": "https://as.example.com",
        "client_id": "dyn",
        "source": "dynamic",
        "redirect_uri": "https://app.example.com/oauth-bridge.html",
        "secret_expires_at": "2030-01-01T00:00:00+00:00",
        "dead": True,
        "encrypted_blob_b64": base64.b64encode(row.encrypted_blob).decode("ascii"),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    assert "never-exported-in-clear" not in str(entry)
    assert client_store_fake.calls == ["enumerate_rows"]


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_client_rows_import_through_the_store_and_count_each_outcome(
    client_store_fake: FakeClientStore, mode: BackupMode
):
    kept = client_store_fake.add_row(
        connector_id="remote", issuer="https://as.example.com", client_id="a", source="dynamic"
    )
    exported = await export_connector_oauth_clients()
    client_store_fake.rows.clear()
    other = client_store_fake.add_row(
        connector_id="remote", issuer="https://as.example.com", client_id="a", source="dynamic"
    )
    fresh = client_store_fake.add_row(
        connector_id="remote", issuer="https://as.example.com", client_id="b", source="dynamic"
    )
    payload = [*exported, *[e for e in await export_connector_oauth_clients() if e["client_id"] == "b"]]
    client_store_fake.rows.remove(fresh)

    report = await import_connector_oauth_clients(payload, mode)

    assert "restore" in client_store_fake.calls
    if mode == "skip":
        assert (report.created, report.updated, report.details["skipped_existing"]) == (1, 0, 1)
        assert {row.client_row_id for row in client_store_fake.rows} == {other.client_row_id, fresh.client_row_id}
    else:
        assert (report.created, report.updated, report.details["skipped_existing"]) == (1, 1, 0)
        assert {row.client_row_id for row in client_store_fake.rows} == {kept.client_row_id, fresh.client_row_id}
    restored = {row.client_row_id: row for row in client_store_fake.rows}
    assert restored[fresh.client_row_id].encrypted_blob == fresh.encrypted_blob


class _ClientsTable:
    """The ``connector_oauth_clients`` table a restore writes; the ``fails_at``-th insert raises.

    It commits as psycopg does: a block of ``transaction()`` begun with none open commits as it
    ends, one begun inside another is a savepoint, and what the connection still holds commits as
    it goes back to the pool; an error undoes the block it leaves.
    """

    def __init__(self, fails_at: int) -> None:
        self.rows: list[Any] = []
        self._work: list[Any] = []
        self._fails_at = fails_at
        self._open = 0

    @asynccontextmanager
    async def _undone_by_an_error(self):
        before = list(self._work)
        try:
            yield self
        except BaseException:
            self._work = before
            raise

    @asynccontextmanager
    async def connection(self):
        async with self._undone_by_an_error():
            yield self
        self.rows = list(self._work)

    @asynccontextmanager
    async def transaction(self):
        self._open += 1
        try:
            async with self._undone_by_an_error():
                yield self
        finally:
            self._open -= 1
        if not self._open:
            self.rows = list(self._work)

    @asynccontextmanager
    async def cursor(self):
        yield self

    async def execute(self, query: Query, params: tuple) -> None:
        if statement_text(query).startswith("INSERT"):
            if len(self._work) + 1 == self._fails_at:
                raise ConnectionError("the database went away")
            self._work.append(params[0])

    async def fetchall(self) -> list[tuple]:
        return []


async def test_a_restore_that_fails_midway_leaves_no_client_row(client_store_fake: FakeClientStore, monkeypatch):
    rows = [
        client_store_fake.add_row(
            connector_id="remote", issuer="https://as.example.com", client_id=name, source="dynamic"
        )
        for name in ("a", "b", "c")
    ]
    table = _ClientsTable(fails_at=3)
    monkeypatch.setattr(client_store, "client_ctx", client_ctx_by_class({PostgresClient: table}))

    with pytest.raises(ConnectionError, match="the database went away"):
        await ConnectorClientStore().restore(rows, overwrite=False)

    assert table.rows == []
