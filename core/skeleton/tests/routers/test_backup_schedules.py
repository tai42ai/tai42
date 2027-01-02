"""The ``schedules`` backup section, driven through the backup router.

The section carries the schedules of the scheduling backend's store as the contract's
``ScheduleRecord`` and reads the ``backend_import_schedules`` result as a
``ScheduleImportReport``. The store and the ``tai42_app.tools`` facet are faked: with no backend
no store is registered, so the read raises and the router records it per-section; a bound backend
round-trips the records. Access control is off, so a keyless row passes the ``runs_as`` write rule.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleRecord
from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.utils.schedule_subject import in_platform_schedule_write

from tai42_skeleton.app import instance
from tai42_skeleton.backup import schedules_section
from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.routers.backup import export_backup, import_backup
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.binding_save_seam import patch_binding_save
from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.schedule_store import FakeScheduleStore
from .._fakes.stored_file_ownership import install_held_stored_files
from .._http_responses import response_data, response_json
from ._backup_request import backup_post

# These tests call the route handlers below the HTTP edge a request runs under.
pytestmark = pytest.mark.usefixtures("http_edge", "access_control_off")


class _FakeTools:
    """A tool registry where ``registered`` names run and return their queued
    result; any other name raises the binding's unknown-tool ``RuntimeError``. The import runs
    only inside the platform's own schedule write."""

    def __init__(self, registered: dict[str, object] | None = None) -> None:
        self._registered = registered or {}
        self.run_calls: list[tuple[str, dict]] = []

    @property
    def import_calls(self) -> list[dict]:
        return [arguments for key, arguments in self.run_calls if key == "backend_import_schedules"]

    async def run_tool(self, key, arguments):
        if key not in self._registered:
            raise UnknownToolError(key)
        if key == "backend_import_schedules":
            assert in_platform_schedule_write()
        self.run_calls.append((key, arguments))
        return self._registered[key]


def _install(monkeypatch, tools: _FakeTools) -> None:
    registry = BackupRegistry()
    register_core_sections(registry)
    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(backup=registry, tools=tools, storage=SimpleNamespace(resource_manager=StoredTemplates())),
    )


_EMPTY_REPORT = {"created": 0, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": []}


def _record(name: str, tool: str, kwargs: dict) -> dict:
    return {
        "name": name,
        "target_kind": "tool",
        "target_name": tool,
        "args": [],
        "kwargs": kwargs,
        "cadence": {"kind": "interval", "every": 60.0, "relative": False},
        "paused": False,
        "ownership": {
            "owner": "deployment",
            "visibility": "private",
            "enabled": True,
            "shared_with": None,
            "transferred_by": None,
            "transferred_at": None,
        },
    }


def _records(*rows: dict) -> list[ScheduleRecord]:
    return [ScheduleRecord.model_validate(row) for row in rows]


# -- no backend: absence is a per-section error, not a crash -----------------


async def test_export_without_backend_records_section_error(monkeypatch):
    _install(monkeypatch, _FakeTools())  # no scheduling tools registered
    resp = await export_backup(backup_post({"sections": ["schedules"]}))
    assert resp.status_code == 200  # still a download, never a 500
    doc = response_json(resp)
    assert "schedules" not in doc["sections"]  # nothing exported
    assert "no scheduling backend registered a schedule store" in doc["errors"]["schedules"]


async def test_import_without_backend_reports_error_and_not_ok(monkeypatch):
    _install(monkeypatch, _FakeTools())
    document = {"version": 1, "sections": {"schedules": [{"name": "nightly"}]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))
    assert data["ok"] is False
    assert "no scheduling backend registered a schedule store" in data["sections"]["schedules"]["errors"][0]


# -- bound backend: the document round-trips opaquely ------------------------


async def test_schedules_round_trip_through_bound_backend(monkeypatch, schedule_store: FakeScheduleStore):
    backend_doc = [_record("hourly", "sync", {}), _record("nightly", "cleanup", {"scope": "all"})]
    import_report = {"created": 2, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": []}
    schedule_store.records = _records(*backend_doc)
    _install(monkeypatch, _FakeTools())

    # Export carries the store's records, by name.
    doc = response_json(await export_backup(backup_post({"sections": ["schedules"]})))
    assert doc["sections"]["schedules"] == backend_doc
    assert doc["errors"] == {}

    # Import hands the whole document back to the backend under ``schedules``, forwarding
    # the per-record mode across the tool boundary (skip is the default). The backend's
    # report maps into the typed section report: its counts fill the typed fields, and its
    # ``skipped_existing`` tally rides ``details``.
    schedule_store.records = []
    tools = _FakeTools({"backend_import_schedules": import_report})
    _install(monkeypatch, tools)
    data = response_data(await import_backup(backup_post({"document": doc, "sections": ["schedules"]})))
    assert data["ok"] is True
    assert data["sections"]["schedules"] == {
        "created": 2,
        "updated": 0,
        "skipped": 0,
        "errors": [],
        "notes": [],
        "details": {"skipped_existing": 0},
        "fanout": None,
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
        "span_release_error": None,
    }
    assert {"schedules": backend_doc, "mode": "skip"} in tools.import_calls


async def test_a_skipping_restore_leaves_a_standing_schedule_whatever_its_row_holds(
    monkeypatch, schedule_store: FakeScheduleStore
):
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    standing = {**_record("nightly", "cleanup", {}), "kwargs": {SCHEDULE_STATE_BINDING_ARG: {"states": "not-a-list"}}}
    new = _record("hourly", "sync", {})
    import_report = {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": []}
    schedule_store.records = _records(_record("nightly", "cleanup", {}))
    tools = _FakeTools({"backend_import_schedules": import_report})
    _install(monkeypatch, tools)

    document = {"version": 1, "sections": {"schedules": [standing, new]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    assert data["ok"] is True
    assert data["sections"]["schedules"]["details"] == {"skipped_existing": 1}
    assert tools.import_calls == [{"schedules": [new], "mode": "skip"}]


@pytest.mark.usefixtures("schedule_store")
async def test_schedules_backend_structured_errors_render_as_strings(monkeypatch):
    # A backend reports a per-row failure as ``{"index", "name", "error"}``; the section
    # maps each to a string for the typed report (list[str]), so a landed restore that a
    # backend partly rejected is reported truthfully rather than failing the typed shape.
    backend_doc = [{"name": "nightly", "cron": "bad"}]
    import_report = {
        "created": 0,
        "updated": 0,
        "skipped": 1,
        "skipped_existing": [],
        "errors": [{"index": 0, "name": "nightly", "error": "unsupported schedule"}],
    }
    tools = _FakeTools({"backend_import_schedules": import_report})
    _install(monkeypatch, tools)

    document = {"version": 1, "sections": {"schedules": backend_doc}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))
    assert data["ok"] is False
    section = data["sections"]["schedules"]
    assert section["skipped"] == 1
    assert section["errors"] == ["schedule 'nightly' (row 0): unsupported schedule"]


async def test_schedules_import_forwards_overwrite_mode(monkeypatch, schedule_store: FakeScheduleStore):
    backend_doc = [_record("nightly", "cleanup", {})]
    import_report = {"created": 0, "updated": 1, "skipped": 0, "skipped_existing": [], "errors": []}
    schedule_store.records = _records(*backend_doc)
    tools = _FakeTools({"backend_import_schedules": import_report})
    _install(monkeypatch, tools)

    document = {"version": 1, "sections": {"schedules": backend_doc}}
    data = response_data(
        await import_backup(backup_post({"document": document, "sections": ["schedules"], "mode": "overwrite"}))
    )
    assert data["ok"] is True
    assert {"schedules": backend_doc, "mode": "overwrite"} in tools.import_calls


# -- the schedule definition check on restore -----------------------------------------------------


def _bound_row(name: str, state: str) -> dict:
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    binding = {"states": [{"state": state, "subject_expr": {"content": ".x"}, "templates": ["t1"]}]}
    return _record(name, "cleanup", {SCHEDULE_STATE_BINDING_ARG: binding})


def _patch_binding_validation(monkeypatch, error_for=None) -> list:
    """Patch the restore's save region: record each admitted ``(binding, holder)``, raise ``error_for(binding)``."""
    return patch_binding_save(monkeypatch, schedules_section, error_for).calls


@pytest.mark.usefixtures("schedule_store")
async def test_a_refused_binding_row_is_not_forwarded_to_the_backend_and_is_reported(monkeypatch):
    from tai42_contract.states.errors import StateNotFoundError

    calls = _patch_binding_validation(
        monkeypatch,
        lambda b: StateNotFoundError("state 'ghost' is not declared") if b.states[0].state == "ghost" else None,
    )
    bad, good, plain = _bound_row("bad", "ghost"), _bound_row("good", "status"), {"name": "plain", "kwargs": {}}
    import_report = {
        "created": 1,
        "updated": 0,
        "skipped": 1,
        "skipped_existing": [],
        # The backend saw [good, plain]: its row 1 is the payload's row 2.
        "errors": [{"index": 1, "name": "plain", "error": "unsupported schedule"}],
    }
    tools = _FakeTools({"backend_import_schedules": import_report})
    _install(monkeypatch, tools)

    document = {"version": 1, "sections": {"schedules": [bad, good, plain]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    assert tools.import_calls == [{"schedules": [good, plain], "mode": "skip"}]
    section = data["sections"]["schedules"]
    assert section["errors"] == [
        "schedule 'bad' (row 0): state 'ghost' is not declared",
        "schedule 'plain' (row 2): unsupported schedule",
    ]
    assert section["skipped"] == 2
    assert section["created"] == 1
    assert [binding.states[0].state for binding, _holder in calls] == ["ghost", "status"]


@pytest.mark.usefixtures("schedule_store")
async def test_a_restored_binding_row_names_its_schedule_as_the_binding_holder(monkeypatch):
    from tai42_skeleton.tools.programs_attach_guard import schedule_holder

    calls = _patch_binding_validation(monkeypatch)
    _install(monkeypatch, _FakeTools({"backend_import_schedules": _EMPTY_REPORT}))

    rows = [_bound_row("nightly", "status"), _bound_row("hourly", "status")]
    document = {"version": 1, "sections": {"schedules": rows}}
    await import_backup(backup_post({"document": document, "sections": ["schedules"]}))

    assert [holder for _binding, holder in calls] == [schedule_holder("nightly"), schedule_holder("hourly")]


@pytest.mark.usefixtures("schedule_store")
async def test_a_malformed_binding_row_is_refused_per_row(monkeypatch):
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    _patch_binding_validation(monkeypatch)
    tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
    _install(monkeypatch, tools)
    malformed = {"name": "bad", "kwargs": {SCHEDULE_STATE_BINDING_ARG: {"states": "not-a-list"}}}

    document = {"version": 1, "sections": {"schedules": [malformed]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    section = data["sections"]["schedules"]
    assert section["skipped"] == 1
    assert section["errors"][0].startswith("schedule 'bad' (row 0): ")
    assert tools.import_calls == [{"schedules": [], "mode": "skip"}]


@pytest.mark.usefixtures("schedule_store")
async def test_a_contract_row_naming_an_id_the_store_lacks_is_kept_from_the_backend(monkeypatch):
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG

    install_held_stored_files(monkeypatch, InMemoryTextStorage({"jq/held": "."}))
    tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
    _install(monkeypatch, tools)
    missing = _record("bad", "cleanup", {SCHEDULE_CONTRACT_ARG: {"start_expr": {"id": "jq/start"}}})
    held = _record("good", "cleanup", {SCHEDULE_CONTRACT_ARG: {"start_expr": {"id": "jq/held"}}})

    document = {"version": 1, "sections": {"schedules": [missing, held]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    section = data["sections"]["schedules"]
    assert section["errors"] == ["schedule 'bad' (row 0): stored id 'jq/start' at start_expr is not a stored template"]
    assert section["skipped"] == 1
    assert tools.import_calls == [{"schedules": [held], "mode": "skip"}]


@pytest.mark.usefixtures("schedule_store")
async def test_a_row_whose_expression_does_not_compile_is_kept_from_the_backend_and_one_that_renders_empty_is_not(
    monkeypatch,
):
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG

    install_held_stored_files(monkeypatch, InMemoryTextStorage({"jq/broken": "{"}))
    serve_owner_views(alice="def marked: tostring;")
    tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
    _install(monkeypatch, tools)
    monkeypatch.setattr(cast(Any, tai42_app)._impl.storage, "resource_manager", instance.app.storage.resource_manager)

    def _row(name: str, owner: str, start: dict) -> dict:
        row = _record(name, "cleanup", {SCHEDULE_CONTRACT_ARG: {"start_expr": start}})
        return {**row, "ownership": {**row["ownership"], "owner": owner}}

    mistyped = _row("mistyped", "alice", {"content": "{"})
    foreign = _row("foreign", "bob", {"content": "{word: (.n | marked)}"})
    own = _row("own", "alice", {"content": "{word: (.n | marked), waiting: ($parked | length)}"})
    stored = _row("stored", "alice", {"id": "jq/broken"})

    empty = _row("empty", "alice", {"content": "{% if starts %}.id{% endif %}", "kwargs": {"starts": False}})

    document = {"version": 1, "sections": {"schedules": [mistyped, foreign, own, stored, empty]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    section = data["sections"]["schedules"]
    assert [error.split(" is refused: ")[0] for error in section["errors"]] == [
        "schedule 'mistyped' (row 0): start_expr",
        "schedule 'foreign' (row 1): start_expr",
    ]
    assert section["skipped"] == 2
    assert tools.import_calls == [{"schedules": [own, stored, empty], "mode": "skip"}]


@pytest.mark.usefixtures("schedule_store")
async def test_a_store_fault_during_the_binding_check_fails_the_section(monkeypatch):
    from tai42_contract.states.errors import StatesError, StatesNotConfiguredError

    for fault in (StatesError("store down"), StatesNotConfiguredError("store down")):
        _patch_binding_validation(monkeypatch, lambda b, fault=fault: fault)
        tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
        _install(monkeypatch, tools)

        document = {"version": 1, "sections": {"schedules": [_bound_row("nightly", "status")]}}
        data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

        assert data["ok"] is False
        assert data["sections"]["schedules"]["errors"] == ["store down"]
        assert data["sections"]["schedules"]["skipped"] == 0
        assert tools.import_calls == []


@pytest.mark.usefixtures("schedule_store")
async def test_a_document_that_is_not_a_row_list_is_forwarded_to_the_backend_unchanged(monkeypatch):
    # Only a row list carries bindings the platform can read; any other document is the backend's
    # to judge, forwarded as it is.
    calls = _patch_binding_validation(monkeypatch)
    tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
    _install(monkeypatch, tools)
    opaque = {"format": "backend-native", "rows": [_bound_row("nightly", "status")]}

    document = {"version": 1, "sections": {"schedules": opaque}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    assert data["ok"] is True
    assert tools.import_calls == [{"schedules": opaque, "mode": "skip"}]
    assert calls == []


async def test_a_store_that_cannot_be_read_is_a_section_error(monkeypatch, schedule_store: FakeScheduleStore):
    schedule_store.failure = ConnectionError("the store is down")
    _install(monkeypatch, _FakeTools())
    doc = response_json(await export_backup(backup_post({"sections": ["schedules"]})))
    assert "schedules" not in doc["sections"]
    assert "the store is down" in doc["errors"]["schedules"]


@pytest.mark.usefixtures("schedule_store")
async def test_a_report_that_is_not_a_schedule_import_report_fails_the_section(monkeypatch):
    # A report missing ``skipped_existing`` is not the contract's shape: the section errors loudly
    # instead of filling zero defaults.
    tools = _FakeTools({"backend_import_schedules": {"created": 1, "updated": 0, "skipped": 0, "errors": []}})
    _install(monkeypatch, tools)
    document = {"version": 1, "sections": {"schedules": [_record("nightly", "cleanup", {})]}}
    data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))
    assert data["ok"] is False
    (error,) = data["sections"]["schedules"]["errors"]
    assert (
        "the scheduling backend's backend_import_schedules returned a report that is not ScheduleImportReport" in error
    )


@pytest.mark.usefixtures("schedule_store")
async def test_an_admin_s_restore_of_a_contract_naming_another_maker_s_private_file_reaches_the_backend(monkeypatch):
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG

    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.stored_file_ownership import stage_another_makers_private_file

    stage_another_makers_private_file(monkeypatch, "x/start")
    tools = _FakeTools({"backend_import_schedules": _EMPTY_REPORT})
    _install(monkeypatch, tools)
    row = _record("held", "cleanup", {SCHEDULE_CONTRACT_ARG: {"start_expr": {"id": "x/start"}}})

    document = {"version": 1, "sections": {"schedules": [row]}}
    with bound_caller_identity("root", is_admin=True):
        data = response_data(await import_backup(backup_post({"document": document, "sections": ["schedules"]})))

    assert data["sections"]["schedules"]["errors"] == []
    assert tools.import_calls == [{"schedules": [row], "mode": "skip"}]
