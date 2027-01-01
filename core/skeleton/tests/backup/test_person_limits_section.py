"""The ``person_limits`` section: each person's override out and back by the person's key, under both import modes."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport

from tai42_skeleton.app import instance
from tai42_skeleton.operations import backup as backup_ops
from tai42_skeleton.operations.limits import store as store_module
from tai42_skeleton.operations.limits.store import PersonLimitsOverride

from .._fakes.person_limits import MemoryPersonLimits, install_person_limits

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_OVERRIDES = {
    "m-one": PersonLimitsOverride(max_agents=3),
    "m-three": PersonLimitsOverride(
        max_publications=3, max_apps=1, max_publication_version_bytes=1000, publish_not_live=True
    ),
    "m-two": PersonLimitsOverride(network_reach="tools-only", share_with_everyone=False),
}
_ARCHIVED = {
    "m-one": {"max_agents": 3},
    "m-three": {"max_publications": 3, "max_apps": 1, "max_publication_version_bytes": 1000, "publish_not_live": True},
    "m-two": {"network_reach": "tools-only", "share_with_everyone": False},
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryPersonLimits]:
    with tai42_app.bound(instance.build_app()):
        yield install_person_limits(monkeypatch, MemoryPersonLimits())


async def _imported(payload: Any, mode: Literal["skip", "overwrite"] = "skip") -> BackupSectionReport:
    document = {"version": 1, "sections": {"person_limits": payload}}
    return (await backup_ops.import_backup(document, ["person_limits"], mode)).sections["person_limits"]


async def test_the_export_is_every_override_by_its_person_without_the_fields_it_leaves_unset(
    store: MemoryPersonLimits,
) -> None:
    store.rows = dict(_OVERRIDES)

    assert await tai42_app.backup.export_section("person_limits") == _ARCHIVED


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_an_import_on_an_empty_store_creates_every_override(
    store: MemoryPersonLimits, mode: Literal["skip", "overwrite"]
) -> None:
    report = await _imported(_ARCHIVED, mode)

    assert report == BackupSectionReport(created=3, details={"skipped_existing": 0})
    assert store.rows == _OVERRIDES


async def test_skip_leaves_an_override_that_stands(store: MemoryPersonLimits) -> None:
    store.rows["m-one"] = PersonLimitsOverride(max_agents=9)

    report = await _imported(_ARCHIVED)

    assert report == BackupSectionReport(created=2, details={"skipped_existing": 1})
    assert store.rows == {**_OVERRIDES, "m-one": PersonLimitsOverride(max_agents=9)}


async def test_overwrite_replaces_an_override_that_stands_whole(store: MemoryPersonLimits) -> None:
    store.rows["m-one"] = PersonLimitsOverride(max_open_sessions=9)

    report = await _imported(_ARCHIVED, "overwrite")

    assert report == BackupSectionReport(created=2, updated=1, details={"skipped_existing": 0})
    assert store.rows == _OVERRIDES


async def test_a_row_that_is_no_override_is_one_error_naming_its_person_and_the_rest_restore(
    store: MemoryPersonLimits,
) -> None:
    report = await _imported({"x": {"max_agents": 0}, "m-one": {"max_agents": 3}})

    (error,) = report.errors
    assert error.startswith("person 'x': max_agents: ")
    assert (report.created, report.skipped) == (1, 1)
    assert store.rows == {"m-one": _OVERRIDES["m-one"]}


async def test_a_payload_that_is_no_mapping_is_the_section_s_error(store: MemoryPersonLimits) -> None:
    report = await _imported([{"max_agents": 3}])

    assert report.errors == ["'list' object has no attribute 'items'"]
    assert store.rows == {}


async def test_a_deployment_with_no_skeleton_database_answers_that_as_the_section_s_error(
    store: MemoryPersonLimits, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "component_store_configured", lambda _component: False)

    report = await _imported(_ARCHIVED)

    (error,) = report.errors
    assert "per-person settings store" in error
    assert store.rows == {}
