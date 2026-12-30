"""The one read of variables for a call: the values in clear, and each reason a name serves none."""

from __future__ import annotations

import base64
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.variables import Variable
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth.crypto import ConnectorBlobUnreadableError, encrypt
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.ownership import check
from tai42_skeleton.variables import resolve
from tai42_skeleton.variables.resolve import resolve_variables
from tai42_skeleton.variables.store import StoredVariable

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _stored(name: str, value: str | None = None, *, sealed: bytes | None = None, **fields: Any) -> StoredVariable:
    record = Variable.model_validate(
        {
            "name": name,
            "owner": "alice",
            "value": value,
            "secret": value is None,
            "created_at": NOW,
            "updated_at": NOW,
            **fields,
        }
    )
    return StoredVariable(record, sealed)


@pytest.fixture(autouse=True)
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The variables that stand, the ownership rule on; returns the names of each store read."""
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32))).decode("ascii"))
    reset_all_settings()
    variables = {
        "REGION": _stored("REGION", "north"),
        "EMPTY": _stored("EMPTY", ""),
        "TOKEN": _stored("TOKEN", sealed=encrypt("s\u00e9cret".encode(), aad="TOKEN")),
        "SWAPPED": _stored("SWAPPED", sealed=encrypt(b"other", aad="TOKEN")),
        "MOVED": _stored("MOVED"),
        "OFF": _stored("OFF", "x", enabled=False),
        "SHARED": _stored("SHARED", "y", visibility="shared", shared_with=["bob"]),
    }
    asked: list[list[str]] = []

    async def read_variables(names: Collection[str]) -> dict[str, StoredVariable]:
        asked.append(list(names))
        return {name: variables[name] for name in names if name in variables}

    async def readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"variables"}

    async def display_name(principal: str) -> str:
        return principal.capitalize()

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(resolve, "read_variables", read_variables)
    monkeypatch.setattr(resolve, "principal_display_name", display_name)
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
    return asked


async def test_plain_and_secret_values_are_served_in_clear_from_one_read(reads: list[list[str]]) -> None:
    values = await resolve_variables(["REGION", "TOKEN", "EMPTY"], owner="alice", reader="Notes")

    assert values == {"REGION": "north", "TOKEN": "s\u00e9cret", "EMPTY": ""}
    assert reads == [["REGION", "TOKEN", "EMPTY"]]


async def test_no_name_reads_nothing(reads: list[list[str]]) -> None:
    assert await resolve_variables([], owner="alice", reader="Notes") == {}
    assert reads == []


async def test_a_sharee_reads_a_variable_shared_with_it() -> None:
    assert await resolve_variables(["SHARED"], owner="bob", reader="Notes") == {"SHARED": "y"}


@pytest.mark.parametrize(
    ("name", "owner", "reason"),
    [
        ("REGION", "bob", "not Bob's to use"),
        ("GONE", "alice", "does not exist (deleted)"),
        ("OFF", "alice", "disabled"),
        ("MOVED", "alice", "has no value"),
    ],
)
async def test_a_name_that_serves_none_refuses_the_call_with_its_reason(name: str, owner: str, reason: str) -> None:
    with bound_caller_identity("alice"), pytest.raises(ConflictError) as refused:
        await resolve_variables(["SHARED", name], owner=owner, reader="Notes")

    assert str(refused.value) == f"Notes cannot read {name}: {reason}"


async def test_a_value_sealed_for_another_variable_is_never_served() -> None:
    with pytest.raises(ConnectorBlobUnreadableError):
        await resolve_variables(["SWAPPED"], owner="alice", reader="Notes")
