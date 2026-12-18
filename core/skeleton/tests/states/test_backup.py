"""The ``states`` backup section's export and import loops, driven with an in-memory fake
store and fake facet doors — no live database.

Export reads the store directly, each declaration with its ``effective_schema``; import hands the
configuration rows to the section's own ``restore_configuration`` path (its rules:
``tests/states/test_configuration_restore.py``), then its ``restore_aliases``/``restore_records``
paths, reporting per-entity outcomes. The feature
gate, version guard and registration seam are covered in ``tests/backup/
test_states_section.py``; the full real-store round-trip in
``tests/backup/test_states_section_integration.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.states.errors import StatesError

import tai42_skeleton.app.instance as instance_mod
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.states import backup as backup_mod
from tai42_skeleton.states.backup import export_states, import_states


class _FakeExportStore:
    """A store stand-in returning canned rows for the exporter's five reads."""

    def __init__(self) -> None:
        self._templates = [{"name": "m", "body": {"kind": "state-template", "name": "m"}}]
        self._declarations = [
            {
                "name": "alerts",
                "description": "the alerts state",
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "subject_kinds": ["thread"],
                "default_subject_kind": "thread",
                "retention_days": 30,
                "effective_schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
            }
        ]

    async def list_templates(self) -> list[dict[str, Any]]:
        return self._templates

    async def list_declarations(self) -> list[dict[str, Any]]:
        return self._declarations

    async def list_attachments_for_state(self, state: str) -> list[dict[str, Any]]:
        return [{"template": "m", "path": ["a"], "parameters": {"k": 1}, "declarations": {"d": 2}}]

    async def list_aliases(self, state: str) -> list[dict[str, Any]]:
        return [
            {
                "alias_kind": "thread",
                "alias_key": "old",
                "canonical_kind": "thread",
                "canonical_key": "new",
                "mode": "switch",
            }
        ]

    async def export_records(self, state: str) -> list[dict[str, Any]]:
        return [
            {
                "target_kind": "agent",
                "target_name": "a",
                "subject_kind": "thread",
                "subject_key": "t1",
                "data": {"n": 1},
            }
        ]


async def test_export_states_reads_the_whole_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_mod, "states_store_configured", lambda: True)
    monkeypatch.setattr(backup_mod, "PostgresStatesStore", _FakeExportStore)
    facet = _FakeStatesFacet()
    monkeypatch.setattr(instance_mod, "_app", SimpleNamespace(states=facet))
    payload = await export_states()
    # Each state's pending saves land before its records are read; a held save raises.
    assert facet.drained == [("alerts", "raise", "backup export")]
    assert payload["version"] == 2
    assert payload["templates"] == [{"kind": "state-template", "name": "m"}]
    assert payload["declarations"][0]["name"] == "alerts"
    assert payload["declarations"][0]["retention_days"] == 30
    assert payload["declarations"][0]["effective_schema"] == {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
    }
    assert payload["attachments"] == [
        {"state": "alerts", "template": "m", "path": ["a"], "parameters": {"k": 1}, "declarations": {"d": 2}}
    ]
    assert payload["aliases"][0]["state"] == "alerts"
    assert payload["aliases"][0]["alias_key"] == "old"
    assert payload["records"][0] == {
        "state": "alerts",
        "target_kind": "agent",
        "target_name": "a",
        "subject_kind": "thread",
        "subject_key": "t1",
        "data": {"n": 1},
    }


class _FakeStatesFacet:
    """A facet stand-in recording import calls.

    States in ``fail`` refuse their alias and record restores, and the alias and record rows of a state in
    ``stored_rows`` are already stored (left untouched without ``overwrite``).
    """

    def __init__(self, *, fail: set[str] | None = None, stored_rows: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.stored_rows = stored_rows or set()
        self.configurations: list[tuple[dict[str, Any], bool]] = []
        self.restored_aliases: list[tuple[str, int]] = []
        self.restored_records: list[tuple[str, int]] = []
        self.restore_overwrite_seen: list[bool] = []
        self.drained: list[tuple[str, str, str]] = []

    async def drain_pending_saves(self, state, *, held, scan):
        self.drained.append((state, held, scan))
        return []

    async def restore_configuration(self, payload, report, *, overwrite):
        self.configurations.append((payload, overwrite))
        report["templates"]["created"] += len(payload.get("templates") or [])

    async def restore_aliases(self, state, rows, *, origin, overwrite):
        if state in self.fail:
            raise StatesError(f"aliases for {state} refused")
        self.restored_aliases.append((state, len(rows)))
        self.restore_overwrite_seen.append(overwrite)
        return len(rows) if state in self.stored_rows and not overwrite else 0

    async def restore_records(self, state, rows, *, origin, overwrite):
        if state in self.fail:
            raise StatesError(f"records for {state} refused")
        self.restored_records.append((state, len(rows)))
        self.restore_overwrite_seen.append(overwrite)
        return len(rows) if state in self.stored_rows and not overwrite else 0


def _wire(monkeypatch: pytest.MonkeyPatch, facet: _FakeStatesFacet) -> None:
    monkeypatch.setattr(backup_mod, "states_store_configured", lambda: True)
    monkeypatch.setattr(instance_mod, "_app", SimpleNamespace(states=facet))


def _payload(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "version": 2,
        "templates": [{"name": "m"}],
        "declarations": [{"name": "alerts", "subject_kinds": ["thread"], "default_subject_kind": "thread"}],
        "attachments": [{"state": "alerts", "template": "m", "path": ["a"], "parameters": {}, "declarations": {}}],
        "aliases": [
            {
                "state": "alerts",
                "alias_kind": "thread",
                "alias_key": "old",
                "canonical_kind": "thread",
                "canonical_key": "new",
                "mode": "switch",
            }
        ],
        "records": [
            {
                "state": "alerts",
                "target_kind": "agent",
                "target_name": "a",
                "subject_kind": "thread",
                "subject_key": "t1",
                "data": {"n": 1},
            }
        ],
    }
    base.update(over)
    return base


async def test_import_restores_the_configuration_rows_then_the_aliases_and_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facet = _FakeStatesFacet()
    _wire(monkeypatch, facet)
    payload = _payload()
    report = await import_states(payload)
    assert facet.configurations == [(payload, False)]
    assert report.details["templates"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert report.details["aliases"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
    assert report.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
    assert report.errors == []
    assert facet.restored_records == [("alerts", 1)]


async def test_import_reports_a_refused_alias_and_record_restore_and_skips_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facet = _FakeStatesFacet(fail={"alerts"})
    _wire(monkeypatch, facet)
    report = await import_states(_payload())
    assert report.details["aliases"]["failed"] == 1
    assert report.details["records"]["failed"] == 1
    assert len(report.errors) == 2


async def test_import_groups_alias_and_record_rows_by_state(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _FakeStatesFacet()
    _wire(monkeypatch, facet)
    payload = _payload(
        aliases=[
            {
                "state": "alerts",
                "alias_kind": "thread",
                "alias_key": "o1",
                "canonical_kind": "thread",
                "canonical_key": "n",
                "mode": "switch",
            },
            {
                "state": "alerts",
                "alias_kind": "thread",
                "alias_key": "o2",
                "canonical_kind": "thread",
                "canonical_key": "n",
                "mode": "switch",
            },
            {
                "state": "status",
                "alias_kind": "thread",
                "alias_key": "o3",
                "canonical_kind": "thread",
                "canonical_key": "n",
                "mode": "switch",
            },
        ],
        records=[
            {
                "state": "alerts",
                "target_kind": "agent",
                "target_name": "a",
                "subject_kind": "thread",
                "subject_key": "t1",
                "data": {"n": 1},
            },
            {
                "state": "status",
                "target_kind": "agent",
                "target_name": "a",
                "subject_kind": "thread",
                "subject_key": "t1",
                "data": {"n": 2},
            },
        ],
        declarations=[],
        attachments=[],
    )
    report = await import_states(payload)
    assert report.details["aliases"] == {"restored": 3, "skipped_existing": 0, "failed": 0}
    assert report.details["records"] == {"restored": 2, "skipped_existing": 0, "failed": 0}
    assert sorted(facet.restored_aliases) == [("alerts", 2), ("status", 1)]
    assert sorted(facet.restored_records) == [("alerts", 1), ("status", 1)]


async def test_import_tolerates_absent_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _FakeStatesFacet()
    _wire(monkeypatch, facet)
    report = await import_states({"version": 2})
    assert report.details["templates"] == {"created": 0, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert report.errors == []


async def test_an_overwrite_import_hands_its_mode_to_the_configuration_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _FakeStatesFacet()
    _wire(monkeypatch, facet)
    payload = _payload()
    with import_mode("overwrite"):
        await import_states(payload)
    assert facet.configurations == [(payload, True)]


async def test_a_skip_restore_leaves_stored_alias_and_record_rows_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _FakeStatesFacet(stored_rows={"alerts"})
    _wire(monkeypatch, facet)
    with import_mode("skip"):
        report = await import_states(_payload(declarations=[], attachments=[]))
    assert facet.restore_overwrite_seen == [False, False]
    assert report.details["aliases"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    assert report.details["records"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    assert report.errors == []


async def test_an_overwrite_restore_replaces_stored_alias_and_record_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _FakeStatesFacet(stored_rows={"alerts"})
    _wire(monkeypatch, facet)
    with import_mode("overwrite"):
        report = await import_states(_payload(declarations=[], attachments=[]))
    assert facet.restore_overwrite_seen == [True, True]
    assert report.details["aliases"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
    assert report.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
