"""What a call carries in ``_meta``: a connection's token, or the owner's connections, variables and the call's id."""

from __future__ import annotations

from collections.abc import Collection, Iterator

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection

from tai42_skeleton.connectors.command_server import call_meta as call_meta_module
from tai42_skeleton.connectors.command_server.call_meta import call_meta
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.operations.errors import ConflictError

from ..conftest import (
    CID,
    CID2,
    install,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from ._servers import command_server, connection_asking, owner_asking

pytestmark = pytest.mark.usefixtures("deployment")


class _Stored:
    """The stored connections and the variables' values, with what each read asked for."""

    def __init__(self) -> None:
        self.records: list[ConnectionRecord] = []
        self.connection_reads: list[tuple[str, str]] = []
        self.variable_reads: list[tuple[list[str], str, str]] = []

    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        self.connection_reads.append((connector_id, principal))
        return [
            sealed_connection(record)
            for record in self.records
            if record.connector_id == connector_id and (record.shared or record.owner == principal)
        ]

    async def resolve_variables(self, names: Collection[str], *, owner: str, reader: str) -> dict[str, str]:
        self.variable_reads.append((list(names), owner, reader))
        if "OFF" in names:
            raise ConflictError(f"{reader} cannot read OFF: disabled")
        return {name: f"{owner}'s {name}" for name in names}


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stored]:
    fake = _Stored()

    async def served(_connection_id: str, *, loaded: tuple[ConnectionRecord, bytes]) -> ConnectionRecord:
        return loaded[0]

    monkeypatch.setattr(resolver, "token_store", lambda: fake)
    monkeypatch.setattr(resolver, "serve_record", served)
    monkeypatch.setattr(call_meta_module, "resolve_variables", fake.resolve_variables)
    install(make_form_stdio_descriptor(), make_oauth_descriptor())
    yield fake
    registry.reset_registry()


async def test_a_connection_s_call_carries_its_access_token_alone() -> None:
    key = connector_adapter_settings().meta_token_key
    assert await call_meta(connection_asking(access_token=SecretStr("tok"))) == {key: "tok"}
    assert await call_meta(connection_asking()) is None


async def test_an_owner_s_call_carries_the_owner_s_own_connections_and_variables_an_id_of_its_own_and_its_deadline(
    stored: _Stored,
) -> None:
    stored.records = [
        make_form_record(owner="carol", config_values={"api_key": "own"}),
        make_oauth_record(connection_id=CID2, owner="carol"),
    ]
    server = command_server(call_timeout_seconds=42.5)
    asking = owner_asking(server, connectors=["widgets", "acme"], variables=["REGION"])
    first, second = await call_meta(asking), await call_meta(asking)
    assert first is not None
    assert second is not None
    assert first.pop("tai42/call") != second.pop("tai42/call")
    assert first == {
        "tai42/connections": {"widgets": {"fields": {"api_key": "own"}}, "acme": {"access_token": "access-tok"}},
        "tai42/variables": {"REGION": "carol's REGION"},
        "tai42/call_seconds": 42.5,
    }
    assert stored.connection_reads == [("widgets", "carol"), ("acme", "carol")] * 2
    assert stored.variable_reads == [(["REGION"], "carol", "Acme")] * 2


async def test_a_connector_that_serves_the_owner_nothing_refuses_the_call(stored: _Stored) -> None:
    stored.records = [make_form_record(connection_id=CID, owner="alice", visibility="shared")]
    with pytest.raises(ConflictError) as refused:
        await call_meta(owner_asking(connectors=["widgets"]))
    assert str(refused.value) == "Acme cannot use widgets: Carol has no usable connection for it"
    with pytest.raises(ConflictError) as gone:
        await call_meta(owner_asking(connectors=["removed"]))
    assert str(gone.value) == "Acme cannot use removed: does not exist (deleted)"


async def test_a_variable_that_serves_the_owner_nothing_refuses_the_call(stored: _Stored) -> None:
    with pytest.raises(ConflictError, match=r"^Acme cannot read OFF: disabled$"):
        await call_meta(owner_asking(variables=["OFF"]))
