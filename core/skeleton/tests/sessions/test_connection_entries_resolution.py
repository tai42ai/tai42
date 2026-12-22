"""A kind's connections setting at a session's resolution: read as the kind's entries, each resolved by its id.

The entries reach the kind on the runtime in the value's order, instances of its own entry class; a value
the entries' schema refuses refuses the turn, ``credential_unresolved`` with ``<setting>: <refusals>``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import ConnectionEntries, ConnectionEntry, ConnectionsSetting
from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.sessions.credentials import CredentialUnresolvedError

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.sessions.actor import engine
from tai42_skeleton.sessions.actor.engine import resolve_credentials
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.runtime import HolderRuntime

from ..operations.sessions._kinds import LabelledEntries, LabelledEntry, NeutralKind
from .conftest import held_session, resolved_connection

_SETTING = "NEUTRAL_CONNECTIONS"


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every shared connection resolved, each as ``(setting, connection id)``, in order."""
    calls: list[tuple[str, str]] = []

    async def shared(setting: str, connection_id: str) -> ResolvedConnection:
        calls.append((setting, connection_id))
        return resolved_connection(shared=True).model_copy(update={"id": connection_id})

    monkeypatch.setattr(engine, "resolve_shared_connection", shared)
    return calls


def _held(declaration: ConnectionsSetting | None) -> HeldSession:
    kind = NeutralKind("listing", connections_setting=declaration)
    kind.credential_settings = []
    return held_session(cast(Any, None), kind=kind, record=SimpleNamespace(owner="p-owner"))


def _handed(held: HeldSession) -> list[ConnectionEntry]:
    return list(HolderRuntime(held, cast(Any, None)).connection_entries)


async def test_the_entries_are_resolved_by_id_and_handed_in_order_as_the_kind_s_class(
    monkeypatch: pytest.MonkeyPatch, resolved: list[tuple[str, str]]
) -> None:
    value = [{"connection_id": "conn-b", "label": "second"}, {"connection_id": "conn-a", "label": "first"}]
    monkeypatch.setenv(_SETTING, json.dumps(value))
    held = _held(ConnectionsSetting(name=_SETTING, entries=LabelledEntries))

    await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert resolved == [(_SETTING, "conn-b"), (_SETTING, "conn-a")]
    assert sorted(held.credentials) == ["conn-a", "conn-b"]
    handed = _handed(held)
    assert handed == [LabelledEntry(connection_id="conn-b", label="second"), LabelledEntry(**value[1])]
    assert all(type(entry) is LabelledEntry for entry in handed)


async def test_an_unset_setting_hands_no_entry(
    monkeypatch: pytest.MonkeyPatch, resolved: list[tuple[str, str]]
) -> None:
    monkeypatch.delenv(_SETTING, raising=False)
    held = _held(ConnectionsSetting(name=_SETTING, entries=ConnectionEntries))

    await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert resolved == []
    assert _handed(held) == []


async def test_a_kind_declaring_no_connections_setting_is_handed_no_entry(
    monkeypatch: pytest.MonkeyPatch, resolved: list[tuple[str, str]]
) -> None:
    monkeypatch.setenv(_SETTING, json.dumps([{"connection_id": "conn-a"}]))
    held = _held(None)

    await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert resolved == []
    assert held.credentials == {}
    assert _handed(held) == []


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        ('{"conn-a": 1}', f"{_SETTING}: Input should be a valid array"),
        ("not json", f"{_SETTING}: Invalid JSON: expected ident at line 1 column 2"),
        (
            '[{"connection_id": "", "label": "x"}]',
            f"{_SETTING}: 0.connection_id: String should have at least 1 character",
        ),
        ('[{"connection_id": "conn-a"}]', f"{_SETTING}: 0.label: Field required"),
        ('[{"connection_id": "conn-a", "label": "x", "extra": 1}]', f"{_SETTING}: 0: Extra inputs are not permitted"),
        (
            '[{"connection_id": "conn-a", "label": "x"}, {"connection_id": "conn-b", "label": "x"}]',
            f"{_SETTING}: Value error, label x is named twice",
        ),
    ],
)
async def test_a_value_the_kind_s_entries_refuse_is_unresolved_with_their_refusal(
    monkeypatch: pytest.MonkeyPatch, resolved: list[tuple[str, str]], value: str, refusal: str
) -> None:
    monkeypatch.setenv(_SETTING, value)
    held = _held(ConnectionsSetting(name=_SETTING, entries=LabelledEntries))

    with pytest.raises(CredentialUnresolvedError) as refused:
        await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert str(refused.value) == refusal
    assert resolved == []


async def test_a_bare_connection_id_is_refused(
    monkeypatch: pytest.MonkeyPatch, resolved: list[tuple[str, str]]
) -> None:
    monkeypatch.setenv(_SETTING, json.dumps(["conn-a"]))
    held = _held(ConnectionsSetting(name=_SETTING, entries=ConnectionEntries))

    with pytest.raises(CredentialUnresolvedError) as refused:
        await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert str(refused.value) == f"{_SETTING}: 0: Input should be an object"
    assert resolved == []
