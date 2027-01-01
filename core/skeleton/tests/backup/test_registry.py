"""The concrete ``BackupRegistry`` — the impl body behind the ``app.backup`` facet.

Pins the registry contract directly (no app, no HTTP): registration order,
the duplicate-name guard, the unknown-name raises, that an exporter runs through
verbatim, and that ``import_section`` validates the importer's result into a
:class:`BackupSectionReport` — awaiting an async importer and raising
:class:`BackupSectionReportError` naming the section on a wrong shape.
"""

from __future__ import annotations

import math
from typing import Any

import pytest
from tai42_contract.backup import BackupSectionInfo, BackupSectionReport

from tai42_skeleton.backup.registry import (
    BackupRegistry,
    BackupSectionReportError,
    _empty_report,
    defer_to_import_end,
    import_mode,
    take_deferred_imports,
)
from tai42_skeleton.backup.sections import register_core_sections


def test_sections_reports_registration_order_and_secret_flag():
    registry = BackupRegistry()
    registry.register_section("alpha", lambda: 1, lambda _p: {}, secret=True)
    registry.register_section("beta", lambda: 2, lambda _p: {})

    assert registry.sections() == [
        BackupSectionInfo(name="alpha", secret=True),
        BackupSectionInfo(name="beta", secret=False),
    ]


def test_core_sections_restore_the_store_before_every_section_naming_a_stored_id():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    assert names[:5] == ["env", "manifest", "storage", "jq_library", "access_control"]


def test_core_sections_restore_the_persons_limits_right_after_the_principals():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    assert names[names.index("access_control") + 1] == "person_limits"


def test_core_sections_restore_the_connectors_before_every_section_naming_a_connection():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    connectors = names.index("connector_categories")
    assert names[connectors : connectors + 7] == [
        "connector_categories",
        "connectors",
        "connector_connections",
        "connector_oauth_clients",
        "sub_mcp",
        "states",
        "versioned_documents",
    ]


def test_core_sections_restore_the_sandbox_profiles_before_the_records_that_name_one():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    profiles = names.index("sandbox_profiles")
    assert profiles < names.index("connectors")
    assert profiles < names.index("versioned_documents")


def test_core_sections_restore_the_documents_before_every_section_naming_an_agent_or_preset():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    documents = names.index("versioned_documents")
    assert names.index("states") < documents
    assert names.index("sandbox_profiles") < documents
    for naming in ("webhooks", "conversations", "conversation_target_config", "schedules"):
        assert documents < names.index(naming), naming


def test_core_sections_restore_the_publications_settings_right_after_the_documents():
    registry = BackupRegistry()
    register_core_sections(registry)
    names = [info.name for info in registry.sections()]
    assert names[names.index("versioned_documents") + 1] == "publication_settings"


def test_register_duplicate_name_raises():
    registry = BackupRegistry()
    registry.register_section("dup", lambda: 1, lambda _p: {})
    with pytest.raises(ValueError, match="already registered"):
        registry.register_section("dup", lambda: 2, lambda _p: {})


async def test_export_section_runs_exporter():
    registry = BackupRegistry()
    registry.register_section("s", lambda: {"value": 42}, lambda _p: {})
    assert await registry.export_section("s") == {"value": 42}


async def test_export_section_awaits_async_exporter_and_returns_its_payload():
    registry = BackupRegistry()

    async def _exporter() -> dict[str, int]:
        return {"value": 42}

    registry.register_section("s", _exporter, lambda _p: {})
    assert await registry.export_section("s") == {"value": 42}


async def test_import_section_runs_importer_with_payload():
    registry = BackupRegistry()
    seen: dict = {}

    def _importer(payload):
        seen["payload"] = payload
        return {"created": 1}

    registry.register_section("s", lambda: None, _importer)
    assert await registry.import_section("s", {"a": 1}) == BackupSectionReport(created=1)
    assert seen["payload"] == {"a": 1}


async def test_import_section_awaits_async_importer_and_returns_typed_report():
    registry = BackupRegistry()

    async def _importer(_payload):
        return BackupSectionReport(created=2, details={"skipped_existing": 1})

    registry.register_section("s", lambda: None, _importer)
    report = await registry.import_section("s", {})
    assert report == BackupSectionReport(created=2, details={"skipped_existing": 1})


async def test_import_section_refuses_wrong_shape_naming_the_section():
    # An importer that returns a non-report shape — a stray top-level field the typed
    # surface forbids — is refused loudly, the error naming the section.
    registry = BackupRegistry()
    registry.register_section("s", lambda: None, lambda _p: {"created": 1, "bogus": True})
    with pytest.raises(BackupSectionReportError, match="'s'"):
        await registry.import_section("s", {})


async def test_a_report_changed_after_it_was_made_is_refused_naming_the_section():
    registry = BackupRegistry()

    def _importer(_payload: Any) -> BackupSectionReport:
        report = BackupSectionReport(created=1)
        broken: list[Any] = report.errors
        broken.append(ValueError("a row was refused"))
        return report

    registry.register_section("s", lambda: None, _importer)
    with pytest.raises(BackupSectionReportError, match="'s'"):
        await registry.import_section("s", {})


@pytest.mark.parametrize(
    "detail", [object(), math.nan, math.inf, "\ud800"], ids=["an object", "nan", "an infinity", "a lone surrogate"]
)
async def test_a_report_whose_details_have_no_json_is_refused_naming_the_section(detail: Any):
    registry = BackupRegistry()
    registry.register_section("s", lambda: None, lambda _p: BackupSectionReport(details={"rows": [detail]}))
    with pytest.raises(BackupSectionReportError, match="'s'"):
        await registry.import_section("s", {})


async def test_an_importer_that_raises_part_way_answers_the_report_it_had_made_with_its_error():
    registry = BackupRegistry()

    async def _importer(_payload: Any) -> BackupSectionReport:
        report = _empty_report()
        report.created += 2
        report.errors.append("row 'c': refused")
        report.skipped += 1
        raise ConnectionError("the store is down")

    registry.register_section("s", lambda: None, _importer)
    assert await registry.import_section("s", {}) == BackupSectionReport(
        created=2, skipped=1, errors=["row 'c': refused", "the store is down"], details={"skipped_existing": 0}
    )


async def test_an_importer_that_raises_before_it_made_a_report_raises_whatever_ran_before_it():
    registry = BackupRegistry()

    async def _fails(_payload: Any) -> BackupSectionReport:
        raise ConnectionError("the store is down")

    registry.register_section("made", lambda: None, lambda _p: _empty_report())
    registry.register_section("s", lambda: None, _fails)
    await registry.import_section("made", {})
    with pytest.raises(ConnectionError, match="the store is down"):
        await registry.import_section("s", {})


async def test_export_unknown_section_raises():
    registry = BackupRegistry()
    with pytest.raises(KeyError, match="unknown backup section"):
        await registry.export_section("nope")


async def test_import_unknown_section_raises():
    registry = BackupRegistry()
    with pytest.raises(KeyError, match="unknown backup section"):
        await registry.import_section("nope", {})


async def _noop(_report: BackupSectionReport) -> None:
    return None


async def _other(_report: BackupSectionReport) -> None:
    return None


def test_an_import_s_deferred_steps_are_taken_once_in_the_order_deferred():
    with import_mode("overwrite"):
        defer_to_import_end("alpha", _noop)
        defer_to_import_end("beta", _other)
        assert take_deferred_imports() == [("alpha", _noop), ("beta", _other)]
        assert take_deferred_imports() == []


def test_a_new_import_starts_with_no_deferred_step_and_the_outer_one_keeps_its_own():
    with import_mode("overwrite"):
        defer_to_import_end("alpha", _noop)
        with import_mode("skip"):
            assert take_deferred_imports() == []
        assert take_deferred_imports() == [("alpha", _noop)]


def test_a_deferral_outside_an_import_raises_naming_the_section():
    with pytest.raises(RuntimeError, match=r"^backup section 'alpha' deferred part of its import outside an import$"):
        defer_to_import_end("alpha", _noop)


def test_taking_the_deferred_steps_outside_an_import_raises():
    with pytest.raises(RuntimeError, match=r"^no backup import is in progress$"):
        take_deferred_imports()
