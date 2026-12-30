"""Whose a custom connector is: its owner's, those it is shared with, and nobody's while it is disabled."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.connectors import ConnectorOutOfReachError
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.ownership import OwnershipAct, RecordDisabledError

from tai42_skeleton.connectors.custom import reach
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import (
    ConnectorUse,
    connector_refusals,
    connectors_in_reach,
    connectors_usable,
    everyones_connectors,
    hold_custom_connectors,
    register_connector,
    unusable_connectors,
    usable_connector,
)

from ..._fakes.ownership_check import every_role_reads_every_feature
from ..conftest import installed, make_oauth_descriptor
from ._records import custom_record

RELAY = "relay_0a1b2c3d"


class _Records:
    """The stored records; ``reads`` counts the reads of their ownership."""

    def __init__(self) -> None:
        self.rows: list[CustomConnectorRecord] = []
        self.reads = 0

    def hold(self, *rows: CustomConnectorRecord) -> None:
        self.rows = list(rows)
        hold_custom_connectors([custom_connector_entry(row) for row in rows])

    async def ownership(self) -> list[tuple[str, CustomConnectorOwnership]]:
        self.reads += 1
        fields = CustomConnectorOwnership.model_fields
        return [
            (row.connector_id, CustomConnectorOwnership(**row.model_dump(include=set(fields)))) for row in self.rows
        ]


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Records]:
    every_role_reads_every_feature(monkeypatch)
    held = _Records()
    monkeypatch.setattr(reach, "custom_connectors_ownership", held.ownership)
    with registry.registrations_fresh():
        register_connector(installed(make_oauth_descriptor()))
        yield held


_SHARED: dict[str, Any] = {"visibility": "shared", "shared_with": ["bob"]}


@pytest.mark.parametrize(
    ("fields", "principal", "read", "used"),
    [
        ({}, "alice", True, True),
        ({}, "bob", False, False),
        (_SHARED, "bob", True, True),
        (_SHARED, "carol", False, False),
        ({"enabled": False}, "alice", True, False),
        ({**_SHARED, "enabled": False}, "bob", False, False),
        ({}, None, True, True),
        ({"enabled": False}, None, True, False),
    ],
    ids=[
        "own",
        "another-s",
        "shared-with",
        "shared-with-others",
        "own-disabled",
        "shared-disabled",
        "nobody-acts",
        "nobody-acts-disabled",
    ],
)
async def test_a_custom_connector_is_reached_and_used_as_its_record_says(
    records: _Records, fields: dict[str, Any], principal: str | None, read: bool, used: bool
) -> None:
    records.hold(custom_record(**fields))

    assert set(await connectors_in_reach(principal)) == {"acme"} | ({RELAY} if read else set())
    assert set(await connectors_usable(principal)) == {"acme"} | ({RELAY} if used else set())
    assert set(everyones_connectors()) == {"acme"}


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
async def test_an_edit_is_the_owner_s_and_free_where_nobody_acts(records: _Records, enabled: bool) -> None:
    records.hold(custom_record(**_SHARED, enabled=enabled))

    permitted = {each: await reach.permitted_connectors(each, OwnershipAct.EDIT) for each in ("alice", "bob", None)}

    assert permitted == {"alice": {RELAY}, "bob": set(), None: {RELAY}}


async def test_a_share_is_seen_with_no_new_entry(records: _Records) -> None:
    records.hold(custom_record())
    assert RELAY not in await connectors_usable("bob")
    records.rows = [custom_record(**_SHARED)]
    assert RELAY in await connectors_usable("bob")


async def test_a_held_connector_whose_record_is_gone_is_nobody_s(records: _Records) -> None:
    records.hold(custom_record())
    records.rows = []
    assert set(await connectors_in_reach("alice")) == {"acme"}
    with pytest.raises(ConnectorOutOfReachError):
        await usable_connector(RELAY, "alice")


@pytest.mark.parametrize("principal", ["alice", "bob", None])
async def test_a_disabled_connector_is_refused_as_disabled_to_those_it_is_for(
    records: _Records, principal: str | None
) -> None:
    records.hold(custom_record(**_SHARED, enabled=False))
    with pytest.raises(RecordDisabledError, match=f"^connector {RELAY} is disabled$") as refused:
        await usable_connector(RELAY, principal)
    assert refused.value.status == 409
    assert await unusable_connectors([RELAY, "acme"], principal) == {RELAY: f"connector {RELAY} is disabled"}


async def test_a_disabled_connector_is_out_of_the_reach_of_anyone_else(records: _Records) -> None:
    records.hold(custom_record(**_SHARED, enabled=False))
    with pytest.raises(ConnectorOutOfReachError, match=f"connector {RELAY} is not yours or does not exist"):
        await usable_connector(RELAY, "carol")


async def test_a_sharee_s_read_of_a_disabled_connector_is_refused_as_disabled(records: _Records) -> None:
    records.hold(custom_record(**_SHARED, enabled=False))
    refusals = await connector_refusals([RELAY, "nope"], "bob", OwnershipAct.READ)
    assert {each: str(refusal) for each, refusal in refusals.items()} == {
        RELAY: f"connector {RELAY} is disabled",
        "nope": "connector nope is not yours or does not exist",
    }


async def test_with_no_custom_connector_held_no_record_is_read(records: _Records) -> None:
    await connectors_in_reach("alice")
    await connectors_usable("alice")
    await unusable_connectors(["nope"], "alice")
    assert records.reads == 0


async def test_a_use_of_an_installed_connector_reads_no_record(records: _Records) -> None:
    records.hold(custom_record())
    assert (await usable_connector("acme", "bob")).descriptor.id == "acme"
    assert records.reads == 0


async def test_a_use_already_admitted_is_the_named_principal_s_of_the_named_connector_alone(records: _Records) -> None:
    records.hold(custom_record())
    admitted = ConnectorUse(RELAY, "alice")

    assert (await usable_connector(RELAY, "alice", admitted=admitted)).descriptor.id == RELAY
    assert records.reads == 0
    with pytest.raises(ConnectorOutOfReachError):
        await usable_connector(RELAY, "carol", admitted=admitted)
    with pytest.raises(ConnectorOutOfReachError):
        await usable_connector(RELAY, "carol", admitted=ConnectorUse("other_0a1b2c3d", "carol"))
    assert records.reads > 0
    hold_custom_connectors([])
    with pytest.raises(ConnectorOutOfReachError):
        await usable_connector(RELAY, "alice", admitted=admitted)


def test_the_custom_connectors_are_replaced_whole_or_one_alone() -> None:
    with registry.registrations_fresh():
        register_connector(installed(make_oauth_descriptor()))
        relay = custom_connector_entry(custom_record())
        other = custom_connector_entry(custom_record(connector_id="other_0a1b2c3d", name="other"))

        hold_custom_connectors([relay, other])
        hold_custom_connectors([], connector_id=RELAY)
        assert {entry.descriptor.id for entry in registry.list_connectors()} == {"acme", "other_0a1b2c3d"}
        hold_custom_connectors([relay])
        assert {entry.descriptor.id for entry in registry.list_connectors()} == {"acme", RELAY}
