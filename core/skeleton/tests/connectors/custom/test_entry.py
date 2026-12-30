"""A record as a registry entry: what it carries, and a record its type does not read."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.providers.registry import CustomSource, hold_custom_connectors
from tai42_skeleton.connectors.session_ttl import session_ttl

from ._records import custom_record


def test_an_entry_carries_its_record_s_words_its_type_and_its_declaration() -> None:
    entry = custom_connector_entry(custom_record(description="Relays."))

    assert (entry.name, entry.display_name, entry.description, entry.icon_url) == ("relay", "Relay", "Relays.", None)
    assert entry.source == CustomSource(type="mcp-command")
    assert entry.source.kind == "custom"
    assert entry.descriptor.id == "relay_0a1b2c3d"
    assert entry.listed_by_its_write is False


@pytest.mark.usefixtures("fresh_connectors")
def test_a_held_record_s_session_life_is_its_connections() -> None:
    hold_custom_connectors([custom_connector_entry(custom_record(session_ttl_seconds=3600))])
    assert session_ttl("relay_0a1b2c3d") == timedelta(hours=1)


def test_a_record_of_a_type_that_is_not_registered_is_no_entry() -> None:
    with pytest.raises(ValueError, match="type gone is not a registered type"):
        custom_connector_entry(custom_record(type="gone"))
