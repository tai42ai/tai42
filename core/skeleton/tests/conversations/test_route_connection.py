"""The connection a route names, read for the route's owner: served, or refused in the words the person reads."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.connectors.store.persistence as persistence_mod
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.conversations.route_connection import RouteConnectionRefusedError, read_route_connection

from ..connectors.conftest import CID, TEST_KEK_B64, install, make_form_record, make_form_stdio_descriptor

ALICE = "user:alice"
BOB = "user:bob"


class _Store:
    """The connection rows, each read recorded."""

    def __init__(self) -> None:
        self.rows: dict[str, StoredConnection] = {}
        self.reads: list[str] = []

    def add(self, record: ConnectionRecord) -> None:
        self.rows[record.connection_id] = sealed_connection(record)

    async def get(
        self, connection_id: str, *, include_expired: bool = False, durable: bool = False
    ) -> StoredConnection | None:
        self.reads.append(connection_id)
        return self.rows.get(connection_id)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    monkeypatch.setenv("CONNECTORS_KEK", TEST_KEK_B64)
    reset_all_settings()
    install(make_form_stdio_descriptor(), cardinality="many")
    fake = _Store()
    monkeypatch.setattr(persistence_mod, "token_store", lambda: fake)
    yield fake
    registry.reset_registry()


async def _refusal(connection_id: str, owner: str) -> str:
    with pytest.raises(RouteConnectionRefusedError) as refused:
        await read_route_connection(connection_id, owner)
    assert str(refused.value) == refused.value.text
    return refused.value.text


@pytest.mark.parametrize(("owner", "visibility"), [(ALICE, "private"), (BOB, "shared")])
async def test_the_owners_own_or_a_shared_connection_is_served_with_one_read(store: _Store, owner, visibility) -> None:
    store.add(make_form_record(owner=owner, visibility=visibility, single=None))
    resolved = await read_route_connection(CID, ALICE)
    assert resolved.id == CID
    assert store.reads == [CID]


async def test_a_connection_out_of_the_owners_reach_is_refused_as_not_theirs(store: _Store) -> None:
    store.add(make_form_record(owner=BOB, single=None))
    assert await _refusal(CID, ALICE) == f"connection {CID} is not yours"


async def test_a_connection_that_is_gone_is_refused_as_deleted(store: _Store) -> None:
    assert await _refusal(CID, ALICE) == f"connection {CID} does not exist (deleted)"


async def test_a_connection_in_error_is_refused_with_the_resolvers_text(store: _Store) -> None:
    broken = make_form_record(owner=ALICE, single=None).rewritten({"state": "error", "state_text": "token refused"})
    store.add(broken)
    assert "token refused" in await _refusal(CID, ALICE)
