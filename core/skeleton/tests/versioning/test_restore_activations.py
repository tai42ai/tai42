"""What a committed restore tells the after-restore step of a kind, whose lines are the section's
``notes``, and the preset kind's step: it announces each live preset whose active text changed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import pytest
from tai42_contract.backup import BackupSectionReport
from tai42_contract.presets import PresetBody
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord

from tai42_skeleton.access_control import policy_version
from tai42_skeleton.app import instance
from tai42_skeleton.app.facets.presets import PresetsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.operations.presets.activation import _announce_restored_presets
from tai42_skeleton.versioning import restore_checks
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents
from tai42_skeleton.versioning.restore_checks import (
    AfterRestoreOutcome,
    RestoreChecker,
    RestoredLive,
    after_restore,
)

from ._backup_pg import FakeVersioningBackupPg

_KIND = "probe-doc"
_T0 = "2024-01-01T00:00:00+00:00"


def _archive(kind: str, *documents: tuple[str, dict[str, Any], bool]) -> dict[str, Any]:
    """An archive of one-version documents of ``kind``: each a name, a body and whether it is live."""
    return {
        "documents": [
            {
                "id": number,
                "kind": kind,
                "name": name,
                "active_version": 1,
                "is_active": is_active,
                "created_at": _T0,
                "ownership": None,
            }
            for number, (name, _body, is_active) in enumerate(documents, 1)
        ],
        "versions": [
            {"id": number, "document_id": number, "version": 1, "body": body, "tags": [], "created_at": _T0}
            for number, (_name, body, _is_active) in enumerate(documents, 1)
        ],
    }


async def test_a_step_is_told_the_names_added_and_those_whose_active_text_changed(
    pg, monkeypatch: pytest.MonkeyPatch
) -> None:
    await import_versioned_documents(
        _archive(_KIND, ("same", {"n": 1}, True), ("b", {"n": 1}, True), ("a", {"n": 1}, True))
    )
    told: list[RestoredLive] = []

    async def _run(restored: RestoredLive) -> AfterRestoreOutcome:
        told.append(restored)
        return AfterRestoreOutcome(notes=["a line", "another"], errors=["a failure"])

    monkeypatch.setitem(restore_checks._after_restore, _KIND, _run)
    archive = _archive(
        _KIND,
        ("same", {"n": 1}, True),
        ("b", {"n": 2}, True),
        ("new", {"n": 1}, True),
        ("gone", {"n": 1}, False),
        ("a", {"n": 2}, True),
    )

    report = await import_versioned_documents(archive, "overwrite")

    assert told == [RestoredLive(added=["new"], changed=["b", "a"])]
    assert report.notes == ["a line", "another"]
    assert (report.created, report.updated, report.errors) == (2, 3, ["a failure"])


@pytest.fixture
def presets_restored_unchecked(pg: FakeVersioningBackupPg, monkeypatch: pytest.MonkeyPatch) -> None:
    """The preset kind restored with no save rule, its active version and body read from the restored rows."""

    async def _check(record: DocumentRecord, body: dict[str, Any]) -> None:
        return None

    @asynccontextmanager
    async def _open() -> AsyncIterator[RestoreChecker]:
        yield _check

    async def _active(_facet: PresetsFacet, name: str) -> ActiveVersion[PresetBody]:
        (row,) = [d for d in pg.documents if (d["kind"], d["name"], d["is_active"]) == ("preset", name, True)]
        (body,) = [
            v["body"] for v in pg.versions if (v["document_id"], v["version"]) == (row["id"], row["active_version"])
        ]
        return ActiveVersion(record_id=row["id"], version=row["active_version"], body=PresetBody.model_validate(body))

    monkeypatch.setitem(restore_checks._openers, "preset", _open)
    monkeypatch.setattr(PresetsFacet, "get_active_versioned_body", _active)


def _preset(units: str) -> dict[str, Any]:
    return PresetBody(base_tool="weather", description="d", fixed_kwargs={"units": units}, extensions=[]).model_dump(
        mode="json"
    )


@pytest.fixture
def announced(process_app_bound: TaiMCP, presets_restored_unchecked: None) -> Any:
    """The names a cascade of base tool ``weather`` was called with; it returns two lines per call and raises
    for ``faulty``."""
    names: list[str] = []

    async def _cascade(name: str) -> Sequence[str]:
        names.append(name)
        if name == "faulty":
            raise RuntimeError("the records are locked")
        return [f"first of {name}", "second"]

    registry = process_app_bound._activation_cascade_registry
    registry.reset()
    instance.app.presets.register_activation_cascade("weather", _cascade)
    yield names
    registry.reset()


async def test_a_restore_announces_each_live_preset_whose_active_text_it_changed(pg, announced: list[str]) -> None:
    first = await import_versioned_documents(
        _archive("preset", ("same", _preset("v1"), True), ("b", _preset("v1"), True), ("a", _preset("v1"), True))
    )
    assert (announced, first.notes) == ([], [])
    archive = _archive(
        "preset",
        ("same", _preset("v1"), True),
        ("b", _preset("v2"), True),
        ("new", _preset("v1"), True),
        ("a", _preset("v2"), True),
    )

    report = await import_versioned_documents(archive, "overwrite")

    assert announced == ["b", "a"]
    assert report.notes == [
        "preset 'b' (version 2): first of b",
        "preset 'b' (version 2): second",
        "preset 'a' (version 2): first of a",
        "preset 'a' (version 2): second",
    ]


_FAULTY = (
    "preset 'faulty' stands at version 2; its activation cascades, which a rollback to version 2 or a new "
    "saved version runs again, did not all run through: the records are locked"
)


async def _overwritten(before: dict[str, Any], after: dict[str, Any]) -> BackupSectionReport:
    """The report of an overwriting restore of ``after`` over ``before``, through a section registry."""
    await import_versioned_documents(before)
    registry = BackupRegistry()
    registry.register_section(
        "documents", export_versioned_documents, partial(import_versioned_documents, mode="overwrite")
    )
    return await registry.import_section("documents", after)


async def test_a_raising_cascade_is_one_error_line_and_the_other_presets_are_still_announced(
    pg, announced: list[str]
) -> None:
    before, after = (
        _archive("preset", *((name, _preset(text), True) for name in ("a", "faulty", "c"))) for text in ("v1", "v2")
    )

    report = await _overwritten(before, after)

    assert announced == ["a", "faulty", "c"]
    assert report.notes == [
        "preset 'a' (version 2): first of a",
        "preset 'a' (version 2): second",
        "preset 'c' (version 2): first of c",
        "preset 'c' (version 2): second",
    ]
    assert report.errors == [_FAULTY]
    assert report.updated == 3
    assert [d["active_version"] for d in pg.documents] == [2, 2, 2]


def _with_a_role(archive: dict[str, Any], scope: str) -> dict[str, Any]:
    """``archive`` with a live role beside its documents, holding ``scope``."""
    role = _archive("role", ("reader", {"scopes": [scope]}, True))
    return {
        "documents": [*archive["documents"], role["documents"][0] | {"id": 9}],
        "versions": [*archive["versions"], role["versions"][0] | {"id": 9, "document_id": 9}],
    }


async def test_the_roles_step_runs_when_a_preset_cascade_raised(
    pg, announced: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    moved: list[list[int]] = []

    async def _record() -> None:
        moved.append([d["active_version"] for d in pg.documents])

    monkeypatch.setattr(policy_version, "record_policy_change", _record)
    before, after = (_with_a_role(_archive("preset", ("faulty", _preset(text), True)), text) for text in ("v1", "v2"))

    report = await _overwritten(before, after)

    assert moved == [[1, 1], [2, 2]]
    assert report.errors == [_FAULTY]


def test_the_preset_kind_registers_its_step() -> None:
    assert after_restore("preset") is _announce_restored_presets
