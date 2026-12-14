"""The connections setting's value: a list of entries, each a connection id beside the kind's own members."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.agent_kinds import ConnectionEntries, ConnectionEntry, ConnectionsSetting


class _NamedEntry(ConnectionEntry):
    label: str


class _NamedEntries(ConnectionEntries):
    root: list[_NamedEntry]  # pyright: ignore[reportIncompatibleVariableOverride]


def _refused_locs(schema: type[ConnectionEntries], raw: str) -> list[tuple[int | str, ...]]:
    with pytest.raises(ValidationError) as refused:
        schema.model_validate_json(raw)
    return [error["loc"] for error in refused.value.errors()]


def test_the_entries_keep_the_value_s_order() -> None:
    entries = ConnectionEntries.model_validate_json('[{"connection_id": "b"}, {"connection_id": "a"}]').root
    assert [entry.connection_id for entry in entries] == ["b", "a"]


def test_a_kind_s_entries_are_instances_of_its_own_entry_class() -> None:
    entries = _NamedEntries.model_validate_json('[{"connection_id": "a", "label": "first"}]').root
    assert entries == [_NamedEntry(connection_id="a", label="first")]
    assert isinstance(entries[0], _NamedEntry)


@pytest.mark.parametrize(
    ("raw", "locs"),
    [
        ('["a"]', [(0,)]),
        ('{"a": 1}', [()]),
        ('[{"connection_id": ""}]', [(0, "connection_id")]),
        ("[{}]", [(0, "connection_id")]),
        ('[{"connection_id": "a", "label": "x"}]', [(0, "label")]),
    ],
)
def test_a_value_that_is_no_list_of_entries_is_refused(raw: str, locs: list[tuple[int | str, ...]]) -> None:
    assert _refused_locs(ConnectionEntries, raw) == locs


def test_a_member_the_kind_s_entry_declares_is_required() -> None:
    assert _refused_locs(_NamedEntries, '[{"connection_id": "a"}]') == [(0, "label")]


@pytest.mark.parametrize("entries", [str, ConnectionEntry, _NamedEntry, "ConnectionEntries"])
def test_a_declaration_whose_schema_is_no_connection_entries_cannot_be_made(entries: object) -> None:
    with pytest.raises(ValidationError) as refused:
        ConnectionsSetting(name="NEUTRAL_CONNECTIONS", entries=entries)  # type: ignore[arg-type]
    assert [error["loc"] for error in refused.value.errors()] == [("entries",)]


def test_a_declaration_takes_the_bare_entries_or_a_kind_s_own() -> None:
    assert ConnectionsSetting(name="NEUTRAL_CONNECTIONS", entries=ConnectionEntries).entries is ConnectionEntries
    assert ConnectionsSetting(name="NEUTRAL_CONNECTIONS", entries=_NamedEntries).entries is _NamedEntries
