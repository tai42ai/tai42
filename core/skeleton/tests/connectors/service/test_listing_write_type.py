"""The servers of a connector whose owner's write alone lists them are left out of every act of a connection."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

import pytest
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.types import ConnectorType, CredentialRule, DefinitionField, register_connector_type

from tai42_skeleton.connectors.custom import reach
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.service.connection_service.listing import list_tools_again
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services
from tai42_skeleton.connectors.service.connection_service.start import start_connect, start_reconnect

from ..conftest import OWNER, form_descriptor
from ..custom._records import custom_record
from .conftest import ORIGIN

NOTES = "notes_0a1b2c3d"
TITLES = [f"{NOTES}_archive", f"{NOTES}_main"]

Hold = Callable[[Literal["connect", "write"]], None]


@pytest.fixture
def hold(harness, monkeypatch: pytest.MonkeyPatch) -> Hold:
    """Hold the custom connector ``notes``, of a type registered here whose servers are listed as asked."""
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", dict(contract_types._CONNECTOR_TYPES))
    _, store, _, _, _ = harness
    monkeypatch.setattr(resolver, "token_store", lambda: store)
    record = custom_record(connector_id=NOTES, name="notes", type="notes", definition={"source": "x"}, owner=OWNER)

    async def ownership() -> list[tuple[str, CustomConnectorOwnership]]:
        return [(NOTES, CustomConnectorOwnership(owner=OWNER))]

    monkeypatch.setattr(reach, "custom_connectors_ownership", ownership)

    def held(listing: Literal["connect", "write"]) -> None:
        register_connector_type(
            ConnectorType(
                id="notes",
                label="Notes",
                description="A server of notes.",
                launch="http",
                listing=listing,
                definition=(DefinitionField(field="source", label="Source", kind="code", required=True),),
                credential=CredentialRule(kinds=("form",)),
                compile=lambda record: form_descriptor(record.connector_id, "archive", "main"),
            )
        )
        registry.hold_custom_connectors([custom_connector_entry(record)])

    return held


async def _every_act() -> None:
    made = await start_connect(
        owner=OWNER, connector_id=NOTES, way="key", fields={"token": "t"}, return_url=None, origin=ORIGIN
    )
    assert isinstance(made, ConnectionRecord)
    held = made.connection_id
    remade = await start_reconnect(connection_id=held, way=None, fields={"token": "u"}, return_url=None, origin=ORIGIN)
    assert isinstance(remade, ConnectionRecord)
    changed = await patch_sub_services(connection_id=held, desired=["main"], return_url=None, origin=ORIGIN)
    assert changed.enabled_sub_services == ["main"]
    await list_tools_again(held, OWNER)


async def test_a_type_listed_by_its_write_is_listed_by_no_act_of_a_connection(harness, hold: Hold) -> None:
    _, _, _, events, _ = harness
    hold("write")
    await _every_act()
    assert events["listings"] == []
    assert events["broadcasts"] == []


async def test_a_type_listed_with_a_connection_is_listed_by_each_act(harness, hold: Hold) -> None:
    _, _, _, events, _ = harness
    hold("connect")
    await _every_act()
    assert [titles for titles, _, _ in events["listings"]] == [TITLES, TITLES, TITLES[1:], TITLES[1:]]
