"""The resolver: the candidate of a use, the state rule and its texts, a connector out of reach, the store reads.

``widgets`` is a connector whose word for its connections is ``workspace``, shown as ``Widgets``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import (
    ConnectionRecord,
    ConnectionRefusal,
    ConnectionState,
    ResolvedConnection,
)
from tai42_contract.connectors.providers import ConnectorCardinality, ConnectorDescriptor
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import RecordDisabledError

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
import tai42_skeleton.connectors.runtime.resolver as resolver_mod
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.resolver import (
    SeveralConnectionsHeldError,
    chosen_signin_record,
    list_connections,
    resolve_by_account,
    resolve_by_id,
    resolve_connection,
    resolve_named_connection,
    resolve_own_connection,
    resolve_shared_connection,
    resolve_signin_connection,
    signin_refusal,
)
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, sealed_connection

from .conftest import CID, CID2, install, make_form_record, make_form_stdio_descriptor, make_oauth_record

CID3 = "33333333-3333-4333-8333-333333333333"
ALICE = "user:alice"
BOB = "user:bob"
OUT_OF_REACH = "connector widgets is not yours or does not exist"


class _Store:
    """The connector's sealed records, each store read counted."""

    def __init__(self) -> None:
        self.records: dict[str, ConnectionRecord] = {}
        self.usable_reads = 0
        self.record_reads = 0

    @property
    def reads(self) -> int:
        return self.usable_reads + self.record_reads

    def add(self, *records: ConnectionRecord) -> None:
        for record in records:
            self.records[record.connection_id] = record

    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        self.usable_reads += 1
        return [
            row for row in await self.live_connections(connector_id) if row.facts.shared or row.facts.owner == principal
        ]

    async def live_connections(self, connector_id: str | None = None) -> list[StoredConnection]:
        rows = [sealed_connection(record) for _, record in sorted(self.records.items())]
        return [row for row in rows if connector_id is None or row.facts.connector_id == connector_id]

    async def account_connection(self, connector_id: str, account_identity: str) -> StoredConnection | None:
        held = [
            row
            for row in await self.live_connections(connector_id)
            if row.facts.account_identity == account_identity and row.facts.state != "revoked"
        ]
        return held[0] if held else None

    async def load(self, connection_id: str, *, durable: bool = False) -> tuple[ConnectionRecord, StoredConnection]:
        self.record_reads += 1
        record = self.records.get(connection_id)
        if record is None:
            raise ConnectionNotFoundError(connection_id)
        return record, sealed_connection(record)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    fake = _Store()
    monkeypatch.setattr(resolver_mod, "token_store", lambda: fake)
    monkeypatch.setattr(resolver_mod, "load_as_stored", fake.load)
    monkeypatch.setattr(refresh_mod, "load_as_stored", fake.load)

    yield fake
    registry.reset_registry()


@pytest.fixture
def identity() -> Iterator[None]:
    token = set_execution_identity(CallerIdentity(user_id="alice", key_fingerprint="fp"))
    yield
    reset_execution_identity(token)


def _install(cardinality: ConnectorCardinality) -> None:
    named = make_form_stdio_descriptor().model_dump() | {"noun": {"one": "workspace", "many": "workspaces"}}
    install(ConnectorDescriptor.model_validate(named), cardinality=cardinality)


def _record(
    cid: str,
    owner: str,
    *,
    shared: bool = False,
    key: str = "k",
    single: bool | None = True,
    account: str | None = None,
) -> ConnectionRecord:
    """A connected record of ``widgets``; ``single`` is ``None`` on a ``many`` connector."""
    return make_form_record(
        connection_id=cid,
        owner=owner,
        visibility="shared" if shared else "private",
        config_values={"api_key": key},
        single=single,
    ).rewritten({"account_identity": account})


def _in_state(record: ConnectionRecord, state: ConnectionState, text: str | None) -> ConnectionRecord:
    fields: dict[str, object] = {"state": state, "state_text": text}
    return record.rewritten({**fields, "config_values": {}} if state == "revoked" else fields)


async def _refusal(resolving) -> str:
    with pytest.raises(ConnectionRefusedByResolverError) as refused:
        await resolving
    return str(refused.value)


# -- the candidate of a one connector ----------------------------------------------------------


async def test_no_principal_bound_is_refused(store: _Store) -> None:
    _install("one")
    assert "no execution identity bound" in await _refusal(resolve_connection("widgets", None))
    assert store.reads == 0


async def test_one_connector_takes_the_principals_own_before_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True, key="shared"), _record(CID2, ALICE, key="own"))
    resolved = await resolve_connection("widgets", ALICE)
    assert (resolved.id, resolved.shared) == (CID2, False)
    assert resolved.credential.fields["api_key"].get_secret_value() == "own"


async def test_one_connector_falls_back_to_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True))
    resolved = await resolve_connection("widgets", ALICE)
    assert (resolved.id, resolved.shared) == (CID, True)


async def test_one_connector_does_not_read_the_connection_named(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE), _record(CID3, BOB))
    assert (await resolve_connection("widgets", ALICE, CID3)).id == CID


@pytest.mark.parametrize("cardinality", ["one", "many"])
async def test_a_principal_with_no_candidate_is_told_to_connect(
    store: _Store, cardinality: ConnectorCardinality
) -> None:
    _install(cardinality)
    store.add(_record(CID, BOB, single=True if cardinality == "one" else None))
    assert await _refusal(resolve_connection("widgets", ALICE)) == "you have no workspace for Widgets: connect it"


async def test_a_replaced_record_holding_no_slot_is_no_candidate(store: _Store) -> None:
    _install("one")
    replaced = _in_state(_record(CID, ALICE, single=False), "revoked", "replaced by Bob's shared workspace")
    store.add(replaced)
    assert await _refusal(resolve_connection("widgets", ALICE)) == "you have no workspace for Widgets: connect it"
    store.add(_record(CID2, BOB, shared=True))
    assert (await resolve_connection("widgets", ALICE)).id == CID2


async def test_a_replaced_record_holding_its_owners_slot_is_refused_before_the_shared_one(store: _Store) -> None:
    _install("one")
    replaced = _in_state(_record(CID, ALICE), "revoked", "replaced by Bob's shared workspace")
    store.add(replaced, _record(CID2, BOB, shared=True))
    assert await _refusal(resolve_connection("widgets", ALICE)) == (
        "your workspace for Widgets is revoked: reconnect it"
    )


# -- a principal's own private connection alone --------------------------------------------------


async def test_the_own_connection_is_served_beside_a_shared_one_in_one_read(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True, key="shared"), _record(CID2, ALICE, key="own"))
    resolved = await resolve_own_connection("widgets", ALICE)
    assert resolved.credential.fields["api_key"].get_secret_value() == "own"
    assert store.reads == 1


@pytest.mark.parametrize("owner", [ALICE, BOB])
async def test_a_shared_connection_is_never_the_own_one_whoever_shared_it(store: _Store, owner: str) -> None:
    _install("one")
    store.add(_record(CID, owner, shared=True))
    assert await _refusal(resolve_own_connection("widgets", ALICE)) == "you have no workspace for Widgets: connect it"


async def test_the_own_connection_in_a_refusing_state_or_out_of_reach_is_refused(store: _Store) -> None:
    _install("one")
    store.add(_in_state(_record(CID, ALICE), "error", "the key was refused"))
    assert await _refusal(resolve_own_connection("widgets", ALICE)) == (
        "your workspace for Widgets: the key was refused"
    )
    registry.reset_registry()
    assert OUT_OF_REACH in await _refusal(resolve_own_connection("widgets", ALICE))


# -- the candidate of a many connector ---------------------------------------------------------


async def test_many_connector_takes_the_named_connection(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE, single=None), _record(CID2, BOB, shared=True, single=None, key="b"))
    resolved = await resolve_connection("widgets", ALICE, CID2)
    assert resolved.credential.fields["api_key"].get_secret_value() == "b"


@pytest.mark.parametrize("named", ["another person's", "a revoked one", "another connector's", "none stored"])
async def test_many_connector_refuses_a_named_connection_that_is_no_candidate(store: _Store, named: str) -> None:
    _install("many")
    store.add(_record(CID, ALICE, single=None))
    others = {
        "another person's": _record(CID3, BOB, single=None),
        "a revoked one": _in_state(_record(CID3, ALICE, single=None), "revoked", None),
        "another connector's": _record(CID3, ALICE, single=None).rewritten({"connector_id": "gadgets"}),
    }
    if named in others:
        store.add(others[named])
    assert await _refusal(resolve_connection("widgets", ALICE, CID3)) == f"connection {CID3} is not yours"


async def test_many_connector_refuses_several_unnamed(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE, single=None), _record(CID2, BOB, shared=True, single=None))
    with pytest.raises(
        SeveralConnectionsHeldError, match=r"^you hold 2 workspaces for Widgets: name one in connection$"
    ):
        await resolve_connection("widgets", ALICE)


async def test_many_connector_takes_the_only_one_not_revoked(store: _Store) -> None:
    _install("many")
    store.add(
        _in_state(_record(CID, ALICE, single=None), "revoked", None),
        _record(CID2, ALICE, single=None),
        _record(CID3, BOB, single=None),
    )
    assert (await resolve_connection("widgets", ALICE)).id == CID2


# -- the state rule and its texts --------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "text", "shared", "refusal"),
    [
        ("error", "the key was refused", False, "your workspace for Widgets: the key was refused"),
        ("error", "the key was refused", True, "the shared workspace for Widgets: the key was refused"),
        ("revoked", "Widgets was changed", False, "your workspace for Widgets is revoked: reconnect it"),
        ("revoked", "Widgets was changed", True, "the shared workspace for Widgets is revoked: Widgets was changed"),
        ("revoked", None, True, "the shared workspace for Widgets is revoked"),
    ],
)
async def test_a_refusing_state_is_told_naming_whose_it_is(
    store: _Store, state: ConnectionState, text: str | None, shared: bool, refusal: str
) -> None:
    _install("one")
    store.add(_in_state(_record(CID, BOB if shared else ALICE, shared=shared), state, text))
    assert await _refusal(resolve_connection("widgets", ALICE)) == refusal
    assert await _refusal(resolve_named_connection(CID, ALICE)) == refusal
    assert await _refusal(resolve_signin_connection("widgets", ALICE)) == refusal


@pytest.mark.parametrize(
    ("shared", "refusal"),
    [
        (False, "your workspace for Widgets is expired: reconnect it"),
        (True, "the shared workspace for Widgets is expired: the sign-in could not be renewed now: timed out"),
    ],
)
async def test_an_expired_connection_cooling_down_is_refused_with_its_text(
    store: _Store, monkeypatch: pytest.MonkeyPatch, shared: bool, refusal: str
) -> None:
    async def _cooling(connection_id: str) -> bool:
        return True

    monkeypatch.setattr(refresh_mod, "refresh_cooldown_active", _cooling)
    _install("one")
    record = make_oauth_record(connector_id="widgets", owner=BOB if shared else ALICE, visibility="private")
    if shared:
        record = record.reshared("*")
    store.add(_in_state(record, "expired", "the sign-in could not be renewed now: timed out"))
    assert await _refusal(resolve_connection("widgets", ALICE)) == refusal


async def test_the_result_carries_the_record_s_facts_and_its_credential(store: _Store) -> None:
    _install("one")
    record = make_oauth_record(connector_id="widgets").rewritten(
        {"details": {"email": "a@example.invalid"}, "settings": {"max_items": 5}}
    )
    store.add(record)
    resolved = await resolve_connection("widgets", ALICE)
    assert resolved.details == {"email": "a@example.invalid"}
    assert resolved.settings == {"max_items": 5}
    assert (resolved.way, resolved.kind, resolved.grant) == (record.way, record.kind, record.grant)
    assert (resolved.state, resolved.single) == ("connected", True)
    assert resolved.expires_at == record.access_token_expires_at
    assert resolved.credential.access_token == SecretStr("access-tok")


@pytest.mark.parametrize(
    "credential",
    [
        {"kind": "none", "config_values": {}},
        {"kind": "external", "access_token": SecretStr("page-at")},
    ],
)
async def test_a_connection_of_a_way_with_no_grant_is_served_what_it_holds(
    store: _Store, credential: dict[str, object]
) -> None:
    _install("one")
    record = _record(CID, ALICE).rewritten(credential)
    store.add(record)
    resolved = await resolve_connection("widgets", ALICE)
    assert resolved.kind == credential["kind"]
    assert resolved.credential.access_token == record.access_token
    assert resolved.credential.fields == record.config_values


# -- a connector out of reach ------------------------------------------------------------------


@pytest.mark.parametrize("state", ["connected", "revoked"])
@pytest.mark.parametrize(
    ("owner", "whose"),
    [(ALICE, "your connection for Widgets"), (BOB, "the shared connection for Widgets")],
)
async def test_a_connection_of_a_connector_out_of_reach_is_refused_whatever_its_state(
    store: _Store, identity: None, owner: str, whose: str, state: ConnectionState
) -> None:
    registry.reset_registry()
    store.add(_in_state(_record(CID, owner, shared=owner == BOB), state, None))
    refusal = f"{whose}: {OUT_OF_REACH}"
    assert await _refusal(resolve_connection("widgets", ALICE)) == refusal
    assert await _refusal(resolve_named_connection(CID, ALICE)) == refusal
    assert await _refusal(resolve_signin_connection("widgets", ALICE)) == refusal
    assert await resolve_by_id(CID) == ConnectionRefusal(refusal)
    if owner == BOB:
        assert await _refusal(resolve_shared_connection("WIDGETS_CONNECTION", CID)) == refusal


async def test_none_held_of_a_connector_out_of_reach_names_the_connector(store: _Store) -> None:
    registry.reset_registry()
    assert await _refusal(resolve_connection("widgets", ALICE)) == OUT_OF_REACH
    assert await _refusal(resolve_signin_connection("widgets", ALICE)) == OUT_OF_REACH
    assert await _refusal(chosen_signin_record("widgets", ALICE)) == OUT_OF_REACH
    assert str(signin_refusal("widgets")) == OUT_OF_REACH


@pytest.mark.parametrize("held", [True, False])
async def test_a_connection_of_a_disabled_connector_is_refused_as_disabled(
    store: _Store, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    async def disabled(connector_id: str, _principal: str | None, **_admitted: Any) -> registry.ConnectorEntry:
        raise RecordDisabledError(CUSTOM_CONNECTOR_KIND, connector_id)

    monkeypatch.setattr(resolver_mod, "usable_connector", disabled)
    refusal = "connector widgets is disabled"
    if held:
        store.add(_record(CID, ALICE))
        refusal = f"your connection for Widgets: {refusal}"
    assert await _refusal(resolve_connection("widgets", ALICE)) == refusal
    assert await _refusal(resolve_signin_connection("widgets", ALICE)) == refusal


# -- the connection a setting or a listing names -----------------------------------------------


async def test_shared_resolver_refuses_with_no_identity_bound(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True))
    assert "no execution identity bound" in await _refusal(resolve_shared_connection("WIDGETS_CONNECTION", CID))
    assert store.reads == 0


async def test_shared_resolver_hands_out_the_shared_connection(store: _Store, identity: None) -> None:
    _install("one")
    store.add(_record(CID, BOB, shared=True))
    assert (await resolve_shared_connection("WIDGETS_CONNECTION", CID)).shared is True


async def test_shared_resolver_refuses_a_connection_not_shared_and_a_missing_one(store: _Store, identity: None) -> None:
    _install("one")
    store.add(_record(CID, BOB))
    refusal = await _refusal(resolve_shared_connection("WIDGETS_CONNECTION", CID))
    assert refusal == f"connection {CID} is not shared"
    refusal = await _refusal(resolve_shared_connection("WIDGETS_CONNECTION", CID2))
    assert refusal == f"connection {CID2} does not exist (deleted)"


async def test_named_resolver_refuses_another_persons_private_connection_and_a_missing_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, BOB))
    assert await _refusal(resolve_named_connection(CID, ALICE)) == f"connection {CID} is not yours"
    assert await _refusal(resolve_named_connection(CID2, ALICE)) == f"connection {CID2} is not yours"


# -- the reads with no principal ---------------------------------------------------------------


async def test_an_account_s_connection_is_served_with_no_principal(store: _Store) -> None:
    _install("many")
    store.add(
        _in_state(_record(CID, ALICE, single=None, account="team-1"), "revoked", None),
        _record(CID2, BOB, single=None, account="team-1", key="b"),
        _record(CID3, BOB, single=None, account="team-2"),
    )
    resolved = await resolve_by_account("widgets", "team-1")
    assert isinstance(resolved, ResolvedConnection)
    assert (resolved.id, resolved.credential.fields["api_key"].get_secret_value()) == (CID2, "b")
    assert await resolve_by_account("widgets", "team-3") is None


async def test_an_account_s_connection_in_a_refusing_state_is_answered_as_a_refusal(store: _Store) -> None:
    _install("many")
    store.add(_in_state(_record(CID, ALICE, single=None, account="team-1"), "error", "the key was refused"))
    refused = ConnectionRefusal("your workspace for Widgets: the key was refused")
    assert await resolve_by_account("widgets", "team-1") == refused
    assert await resolve_by_id(CID) == refused


async def test_a_connection_is_served_by_its_id_with_no_principal(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE))
    resolved = await resolve_by_id(CID)
    assert isinstance(resolved, ResolvedConnection)
    assert resolved.id == CID
    assert await resolve_by_id(CID2) is None


async def test_every_connection_of_a_connector_is_listed_by_its_facts(store: _Store) -> None:
    _install("one")
    own = _record(CID, ALICE)
    ended = _in_state(_record(CID2, BOB, single=False), "revoked", None)
    store.add(own, ended, _record(CID3, BOB).rewritten({"connector_id": "gadgets"}))
    assert await list_connections("widgets") == [own.facts(), ended.facts()]


# -- one store read per use --------------------------------------------------------------------


async def test_a_one_use_is_one_store_read(store: _Store) -> None:
    _install("one")
    store.add(_record(CID, ALICE), _record(CID2, BOB, shared=True))
    assert (await resolve_connection("widgets", ALICE)).id == CID
    assert (store.usable_reads, store.record_reads) == (1, 0)


async def test_a_many_use_naming_its_connection_is_one_store_read(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE, single=None), _record(CID2, ALICE, single=None))
    assert (await resolve_connection("widgets", ALICE, CID2)).id == CID2
    assert (store.usable_reads, store.record_reads) == (0, 1)


async def test_a_many_use_naming_no_connection_is_one_store_read(store: _Store) -> None:
    _install("many")
    store.add(_record(CID, ALICE, single=None), _record(CID2, BOB, single=None))
    assert (await resolve_connection("widgets", ALICE)).id == CID
    assert store.reads == 1


# -- the sign-in's record, chosen and not served -----------------------------------------------


async def test_the_chosen_sign_in_record_is_the_principal_s_own_before_the_shared_one(store: _Store) -> None:
    _install("one")
    store.add(_record(CID2, BOB, shared=True))
    chosen = await chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert chosen.connection_id == CID2
    store.add(_record(CID, ALICE))
    chosen = await chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert chosen.connection_id == CID
    assert store.reads == 2


async def test_no_sign_in_connection_is_reached_where_none_is_held_or_shared(store: _Store) -> None:
    _install("one")
    store.add(_record(CID3, BOB))
    assert await chosen_signin_record("widgets", ALICE) is None
    assert await resolve_signin_connection("widgets", ALICE) is None
    assert str(signin_refusal("widgets")) == "you have no workspace for Widgets: connect it"


async def test_a_sign_in_record_in_a_refusing_state_is_chosen_as_stored_and_nothing_refreshed(store: _Store) -> None:
    _install("one")
    store.add(_in_state(_record(CID, ALICE), "revoked", None))
    chosen = await chosen_signin_record("widgets", ALICE)
    assert chosen is not None
    assert (chosen.connection_id, chosen.state) == (CID, "revoked")
    assert (store.usable_reads, store.record_reads) == (1, 0)
