"""The three resolvers: the choice of a connection, the one state rule, whose refusal, a use's store reads."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import LiveConnection

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
import tai42_skeleton.connectors.runtime.resolver as resolver_mod
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError

from .conftest import CID, CID2, installed, make_form_record, make_form_stdio_descriptor

CID3 = "33333333-3333-4333-8333-333333333333"
ALICE = "user:alice"
BOB = "user:bob"


class _Store:
    """The connector's sealed records, each store read counted."""

    def __init__(self) -> None:
        self.records: dict[str, ConnectionRecord] = {}
        # The plaintext slot columns ``(connector_id, owner, visibility)`` a restore wrote, where they
        # differ from the sealed record's.
        self.columns: dict[str, tuple[str, str, str]] = {}
        # Records the connector's slot does not arbitrate: a replaced record written beside its owner's private one.
        self.unslotted: set[str] = set()
        self.usable_reads = 0
        self.record_reads = 0

    @property
    def reads(self) -> int:
        return self.usable_reads + self.record_reads

    def add(self, record: ConnectionRecord) -> None:
        self.records[record.connection_id] = record

    async def usable_connections(self, connector_id: str, principal: str) -> list[LiveConnection]:
        self.usable_reads += 1
        rows = [
            LiveConnection(
                connection_id=cid,
                owner=owner,
                visibility=visibility,  # type: ignore[arg-type]
                single=cid not in self.unslotted,
                blob=_sealed(r),
            )
            for cid, r in sorted(self.records.items())
            for column_connector, owner, visibility in [self.columns.get(cid, (r.connector_id, r.owner, r.visibility))]
            if column_connector == connector_id
        ]
        return [row for row in rows if row.visibility == "shared" or row.owner == principal]

    async def load(self, connection_id: str, *, include_expired: bool = False) -> tuple[ConnectionRecord, bytes]:
        self.record_reads += 1
        record = self.records.get(connection_id)
        if record is None:
            raise ConnectionNotFoundError(connection_id)
        return record, _sealed(record)


def _sealed(record: ConnectionRecord) -> bytes:
    return crypto.encrypt(record.to_storage_json().encode(), aad=record.connection_id)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    fake = _Store()
    monkeypatch.setattr(resolver_mod, "token_store", lambda: fake)
    monkeypatch.setattr(resolver_mod, "load_record_with_blob", fake.load)
    monkeypatch.setattr(refresh_mod, "load_record_with_blob", fake.load)

    async def _no_claim(connection_id: str, seconds: int) -> bool:
        return False

    monkeypatch.setattr(refresh_mod, "claim_keep_alive", _no_claim)
    refresh_mod.reset_keep_alive_stamps()
    yield fake
    registry.reset_registry()


def _install(cardinality: str) -> None:
    registry.reset_registry()
    registry.register_connector(installed(make_form_stdio_descriptor(), cardinality=cardinality))  # type: ignore[arg-type]


def _record(cid: str, owner: str, *, shared: bool = False, key: str = "k") -> ConnectionRecord:
    return make_form_record(
        connection_id=cid, owner=owner, visibility="shared" if shared else "private", config_values={"api_key": key}
    )


@pytest.fixture
def identity() -> Iterator[None]:
    token = set_execution_identity(CallerIdentity(user_id="alice", key_fingerprint="fp"))
    yield
    reset_execution_identity(token)


async def test_a_connector_no_installed_item_ships_is_refused(store: _Store) -> None:
    registry.reset_registry()
    with pytest.raises(ConnectionRefusedByResolverError, match="connector widgets is not installed"):
        await resolver_mod.resolve_connection("widgets", ALICE)


async def test_no_principal_bound_is_refused(store: _Store) -> None:
    _install("one")
    with pytest.raises(ConnectionRefusedByResolverError, match="no execution identity bound"):
        await resolver_mod.resolve_connection("widgets", None)


async def test_one_connector_takes_the_principals_own_before_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True, key="shared"))
    store.add(_record(CID2, ALICE, key="own"))
    resolved = await resolver_mod.resolve_connection("widgets", ALICE)
    assert resolved.id == CID2
    assert resolved.shared is False
    assert resolved.credential.fields["api_key"].get_secret_value() == "own"


async def test_one_connector_falls_back_to_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True, key="shared"))
    resolved = await resolver_mod.resolve_connection("widgets", ALICE)
    assert (resolved.id, resolved.shared) == (CID, True)


async def test_one_connector_with_none_held_is_refused(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB))
    with pytest.raises(ConnectionRefusedByResolverError, match=f"no connection for widgets: {ALICE} has none"):
        await resolver_mod.resolve_connection("widgets", ALICE)


@pytest.mark.parametrize("cardinality", ["one", "many"])
@pytest.mark.parametrize(
    ("columns", "principal"),
    [(("widgets", ALICE, "shared"), BOB), (("widgets", BOB, "private"), BOB), (("gadgets", ALICE, "private"), ALICE)],
    ids=["marked shared", "owner moved", "connector moved"],
)
async def test_a_restored_slot_disagreeing_with_its_sealed_record_is_refused(
    store: _Store, cardinality: str, columns: tuple[str, str, str], principal: str
) -> None:
    """A restore writes the slot columns from the backup's plain text beside the sealed blob: columns that
    hand Alice's private ``widgets`` connection to Bob, or to a ``gadgets`` request, are refused, never handed out."""
    _install(cardinality)
    registry.register_connector(
        installed(make_form_stdio_descriptor(connector_id="gadgets"), cardinality=cardinality)  # type: ignore[arg-type]
    )
    store.add(_record(CID, ALICE))
    store.columns[CID] = columns
    with pytest.raises(ConnectionRefusedByResolverError, match=f"connection {CID}: its stored slot disagrees"):
        await resolver_mod.resolve_connection(columns[0], principal)


async def test_many_connector_takes_the_named_connection(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE, key="a"))
    store.add(_record(CID2, ALICE, key="b"))
    resolved = await resolver_mod.resolve_connection("widgets", ALICE, CID2)
    assert resolved.credential.fields["api_key"].get_secret_value() == "b"


async def test_many_connector_refuses_a_connection_not_yours(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE))
    store.add(_record(CID3, BOB))
    with pytest.raises(ConnectionRefusedByResolverError, match=f"connection {CID3} is not yours"):
        await resolver_mod.resolve_connection("widgets", ALICE, CID3)


async def test_many_connector_refuses_several_unnamed_naming_them(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE))
    store.add(_record(CID2, BOB, shared=True))
    with pytest.raises(ConnectionRefusedByResolverError, match="holds 2 connections; name one in connection") as exc:
        await resolver_mod.resolve_connection("widgets", ALICE)
    assert CID in str(exc.value)
    assert CID2 in str(exc.value)


async def test_many_connector_takes_the_only_one(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE))
    store.add(_record(CID3, BOB))
    assert (await resolver_mod.resolve_connection("widgets", ALICE)).id == CID


async def test_own_revoked_connection_is_refused_in_the_persons_words(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE).rewritten({"state": "revoked"}))
    with pytest.raises(ConnectionRefusedByResolverError, match="your connection for widgets is revoked: reconnect it"):
        await resolver_mod.resolve_connection("widgets", ALICE)


def _replaced(cid: str, owner: str) -> ConnectionRecord:
    return _record(cid, owner).rewritten(
        {"state": "revoked", "state_text": "replaced by Bob's shared connection on 2026-12-01", "config_values": {}}
    )


async def test_a_replaced_record_beside_its_owners_private_one_decides_nothing(store: _Store) -> None:
    _install("one")
    store.add(_replaced(CID, ALICE))
    store.unslotted.add(CID)
    store.add(_record(CID2, ALICE, key="own"))
    resolved = await resolver_mod.resolve_connection("widgets", ALICE)
    assert resolved.id == CID2


async def test_a_replaced_record_its_owner_holds_alone_is_refused_naming_it(store: _Store) -> None:
    _install("one")
    store.add(_record(CID2, BOB, shared=True))
    store.add(_replaced(CID, ALICE))
    with pytest.raises(ConnectionRefusedByResolverError, match="your connection for widgets is revoked: reconnect it"):
        await resolver_mod.resolve_connection("widgets", ALICE)


async def test_a_setting_naming_a_replaced_record_is_refused_as_not_shared(store: _Store, identity: None) -> None:
    _install("one")
    store.add(_replaced(CID, BOB))
    with pytest.raises(
        ConnectionRefusedByResolverError,
        match=f"setting WIDGETS_CONNECTION names connection {CID}, which is not shared",
    ):
        await resolver_mod.resolve_shared_connection("WIDGETS_CONNECTION", CID)


async def test_shared_errored_connection_is_refused_for_an_administrator(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True).rewritten({"state": "error", "state_text": "boom"}))
    with pytest.raises(
        ConnectionRefusedByResolverError,
        match="the deployment's shared connection for widgets is error: an administrator must reconnect it",
    ):
        await resolver_mod.resolve_connection("widgets", ALICE)


async def test_a_named_connection_in_a_refusing_state_is_refused_naming_its_owner(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE).rewritten({"state": "revoked"}))
    with pytest.raises(
        ConnectionRefusedByResolverError, match=f"connection {CID} is revoked: its owner must reconnect it"
    ):
        await resolver_mod.resolve_named_connection(CID, ALICE)


async def test_shared_resolver_refuses_with_no_identity_bound(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True))
    with pytest.raises(ConnectionRefusedByResolverError, match="no execution identity bound"):
        await resolver_mod.resolve_shared_connection("WIDGETS_CONNECTION", CID)


async def test_shared_resolver_refuses_a_private_connection(store: _Store, identity: None) -> None:
    _install("one")
    store.add(_record(CID, BOB))
    with pytest.raises(
        ConnectionRefusedByResolverError,
        match=f"setting WIDGETS_CONNECTION names connection {CID}, which is not shared",
    ):
        await resolver_mod.resolve_shared_connection("WIDGETS_CONNECTION", CID)


async def test_shared_resolver_hands_out_the_shared_connection(store: _Store, identity: None) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True))
    assert (await resolver_mod.resolve_shared_connection("WIDGETS_CONNECTION", CID)).shared is True


async def test_named_resolver_refuses_another_persons_private_connection(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB))
    with pytest.raises(ConnectionRefusedByResolverError, match=f"connection {CID} is not yours"):
        await resolver_mod.resolve_named_connection(CID, ALICE)


async def test_a_one_use_is_one_store_read(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE))
    store.add(_record(CID2, BOB, shared=True))
    assert (await resolver_mod.resolve_connection("widgets", ALICE)).id == CID
    assert (store.usable_reads, store.record_reads) == (1, 0)


async def test_a_many_use_naming_its_connection_is_one_store_read(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE))
    store.add(_record(CID2, ALICE, key="k2"))
    assert (await resolver_mod.resolve_connection("widgets", ALICE, CID2)).id == CID2
    assert (store.usable_reads, store.record_reads) == (0, 1)


async def test_a_many_use_naming_no_connection_is_one_store_read(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE))
    store.add(_record(CID2, BOB))
    assert (await resolver_mod.resolve_connection("widgets", ALICE)).id == CID
    assert store.reads == 1


async def test_the_chosen_sign_in_record_is_the_principal_s_own_before_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE))
    store.add(_record(CID2, BOB, shared=True))
    chosen = await resolver_mod.chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert chosen.connection_id == CID
    assert store.reads == 1


async def test_the_chosen_sign_in_record_falls_back_to_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID2, BOB, shared=True))
    chosen = await resolver_mod.chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert chosen.connection_id == CID2


async def test_no_sign_in_record_is_chosen_where_none_is_held_or_shared(store: _Store) -> None:
    _install("one")
    store.add(_record(CID3, BOB))
    assert await resolver_mod.chosen_signin_record("widgets", ALICE) is None
    assert store.reads == 1


async def test_a_sign_in_record_in_a_refusing_state_is_chosen_as_stored_and_nothing_refreshed(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE).rewritten({"state": "revoked"}))
    chosen = await resolver_mod.chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert (chosen.connection_id, chosen.state) == (CID, "revoked")
    assert (store.usable_reads, store.record_reads) == (1, 0)
