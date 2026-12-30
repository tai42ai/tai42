"""The ``variables`` backup section: what it carries, and the row it refuses alone."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from typing import Any

import pytest

from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.variables import backup
from tai42_skeleton.variables import store as variable_store
from tai42_skeleton.variables.backup import export_variables, import_variables
from tai42_skeleton.variables.store import RestoreVariableOutcome, StoredVariable

from ..variables._memory_store import NOW, MemoryVariables, stored_variable


class _Store(MemoryVariables):
    async def restore_variables(
        self, variables: Sequence[StoredVariable], *, overwrite: bool
    ) -> list[RestoreVariableOutcome]:
        outcomes: list[RestoreVariableOutcome] = []
        for stored in variables:
            name = stored.record.name
            stands = name in self
            if stands and not overwrite:
                outcomes.append("skipped_existing")
                continue
            self[name] = stored
            outcomes.append("updated" if stands else "created")
        return outcomes


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    memory = _Store()
    for name in ("read_every_variable", "restore_variables"):
        monkeypatch.setattr(backup, name, getattr(memory, name))
    return memory


def _held(store: _Store) -> dict[str, tuple[dict[str, Any], bytes | None]]:
    return {
        name: (stored.record.model_dump(exclude={"sealed_value_b64"}), stored.sealed_value)
        for name, stored in store.items()
    }


async def test_a_secret_travels_as_its_ciphertext_and_every_row_returns_as_it_was(store: _Store) -> None:
    for each in (
        stored_variable("REGION", " two\nlines ", visibility="shared", shared_with="*"),
        stored_variable("TOKEN", sealed=b"\x01sealed\xff", owner="bob", enabled=False),
        stored_variable("MOVED", transferred_by="root", transferred_at=NOW),
    ):
        store[each.record.name] = each
    before = _held(store)

    exported = await export_variables()
    assert {row["name"]: (row["value"], row["sealed_value_b64"]) for row in exported} == {
        "MOVED": (None, None),
        "REGION": (" two\nlines ", None),
        "TOKEN": (None, base64.b64encode(b"\x01sealed\xff").decode()),
    }

    store.clear()
    report = await import_variables(exported)

    assert (report.created, report.updated, report.skipped, report.errors) == (3, 0, 0, [])
    assert _held(store) == before


async def test_a_deployment_with_no_database_exports_no_section(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(variable_store, "component_store_configured", lambda _component: False)

    with pytest.raises(NotSupportedError, match="the variable store is not configured"):
        await export_variables()


@pytest.mark.parametrize(("mode", "value", "counts"), [("skip", "south", (0, 0, 1)), ("overwrite", "north", (0, 1, 0))])
async def test_a_standing_variable_is_left_or_replaced(
    store: _Store, mode: Any, value: str, counts: tuple[int, int, int]
) -> None:
    store["REGION"] = stored_variable("REGION", "north")
    exported = await export_variables()
    store["REGION"] = stored_variable("REGION", "south", owner="bob")

    report = await import_variables(exported, mode)

    assert store["REGION"].record.value == value
    assert (report.created, report.updated, report.details["skipped_existing"]) == counts


async def test_a_row_that_is_no_variable_is_refused_alone(store: _Store) -> None:
    store["REGION"] = stored_variable("REGION", "north")
    [row] = await export_variables()
    store.clear()

    refused = [{**row, "name": "region"}, {**row, "owner": ""}, {**row, "sealed_value_b64": "c2VhbGVk"}, "none"]
    report = await import_variables([*refused, row])

    assert (report.created, report.skipped, list(store)) == (1, 4, ["REGION"])
    assert report.errors[0].startswith("variable 'region': ")
    assert "variable name region must match ^[A-Z][A-Z0-9_]{0,63}$" in report.errors[0]
    assert "a plain variable holds no sealed value" in report.errors[2]
    assert [error.partition(":")[0] for error in report.errors] == [
        "variable 'region'",
        "variable 'REGION'",
        "variable 'REGION'",
        "variable None",
    ]
