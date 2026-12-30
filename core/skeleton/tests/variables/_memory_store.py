"""The variables' store in memory, put in the place of the table for the doors and the backup section."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.variables import Variable

from tai42_skeleton.variables import ownership, store
from tai42_skeleton.variables.store import StoredVariable

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def stored_variable(
    name: str, value: str | None = None, *, sealed: bytes | None = None, owner: str = "alice", **fields: Any
) -> StoredVariable:
    """A variable of ``owner``'s, secret where it is given no plain ``value``."""
    record = Variable.model_validate(
        {
            "name": name,
            "value": value,
            "secret": value is None,
            "owner": owner,
            "created_at": NOW,
            "updated_at": NOW,
            **fields,
        }
    )
    return StoredVariable(record, sealed)


class MemoryVariables(dict[str, StoredVariable]):
    """The variables that stand, by name."""

    async def read_every_variable(self) -> list[StoredVariable]:
        return [self[name] for name in sorted(self)]

    async def read_variables(self, names: Collection[str]) -> dict[str, StoredVariable]:
        return {name: self[name] for name in names if name in self}

    async def create_variable(self, stored: StoredVariable) -> bool:
        return self.setdefault(stored.record.name, stored) is stored

    async def write_variable_value(self, stored: StoredVariable) -> bool:
        if stored.record.name not in self:
            return False
        self[stored.record.name] = stored
        return True

    async def write_variable_ownership(self, variable: Variable) -> bool:
        self[variable.name] = replace(self[variable.name], record=variable)
        return True

    async def delete_variable(self, name: str) -> bool:
        return self.pop(name, None) is not None


def install_memory_variables(monkeypatch: pytest.MonkeyPatch, *variables: StoredVariable) -> MemoryVariables:
    """Put ``variables`` in memory in the place of the store the operations and the kind's ownership read."""
    memory = MemoryVariables({stored.record.name: stored for stored in variables})
    for name in (
        "read_every_variable",
        "read_variables",
        "create_variable",
        "write_variable_value",
        "write_variable_ownership",
        "delete_variable",
    ):
        monkeypatch.setattr(store, name, getattr(memory, name))
    monkeypatch.setattr(store, "variable_store_configured", lambda: True)
    for name in ("read_variables", "write_variable_ownership"):
        monkeypatch.setattr(ownership, name, getattr(memory, name))
    return memory
