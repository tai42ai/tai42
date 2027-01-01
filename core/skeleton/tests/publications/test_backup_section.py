"""The ``publication_settings`` backup section: each publication's settings row, by the publication's name."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublishedFiles,
    UploadSource,
)

from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import BackupMode
from tai42_skeleton.operations import backup as backup_ops
from tai42_skeleton.publications.bodies import content_body, empty_body
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import publication_store

# The door's edge settles the writer's exit its change owes; these tests drive the door below it.
pytestmark = pytest.mark.usefixtures("writer_exit_edge", "publications_pg", "bound_app")

_DEFAULTS = PublicationSettingsRow()


@pytest.fixture
def bound_app() -> Iterator[None]:
    with tai42_app.bound(instance.build_app()):
        yield


async def _made(name: str, **settings: Any) -> None:
    """The app ``name`` with content in its version 1 and ``settings``."""
    body = content_body(empty_body("app"), files=PublishedFiles(count=1, bytes=5), source=UploadSource())
    ownership = PublicationOwnership(owner="alice")
    await publication_store().create(name, body, ownership, PublicationSettings(**settings))


async def _under_test(name: str) -> str:
    """The token of a version of ``name`` published not live."""
    store = publication_store()
    body = content_body(
        (await store.get(name)).live.body, files=PublishedFiles(count=1, bytes=5), source=UploadSource()
    )
    await store.publish(name, body, live=False)
    assert body.preview is not None
    return body.preview


async def _row(name: str) -> PublicationSettingsRow:
    return await publication_settings_store().get((await publication_store().get(name)).document_id)


async def _exported() -> Any:
    return await tai42_app.backup.export_section("publication_settings")


async def _imported(payload: Any, mode: BackupMode = "skip") -> BackupSectionReport:
    document = {"version": 1, "sections": {"publication_settings": payload}}
    return (await backup_ops.import_backup(document, ["publication_settings"], mode)).sections["publication_settings"]


def _entry(**given: Any) -> dict[str, Any]:
    return {"tools": [], "sandbox_profile": None, "target": None, "domain": None, "test_token": None, **given}


async def _wiped(*names: str) -> None:
    """Every column of ``names`` back at its default."""
    for name in names:
        async with publication_settings_store().held((await publication_store().get(name)).document_id) as held:
            await held.put(_DEFAULTS)


async def test_the_export_is_each_row_that_stands_by_its_publication_s_name():
    await _made("plain")
    await _made("status", tools=["relay"], sandbox_profile="small", domain="status.example")
    token = await _under_test("status")

    assert await _exported() == {
        "status": _entry(tools=["relay"], sandbox_profile="small", domain="status.example", test_token=token)
    }


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_an_exported_row_is_restored_whole_where_none_stands(mode: BackupMode):
    await _made("events", target="line")
    await _made("status", tools=["relay"], sandbox_profile="small", domain="status.example")
    await _under_test("status")
    rows = {name: await _row(name) for name in ("events", "status")}
    exported = await _exported()
    await _wiped("events", "status")

    report = await _imported(exported, mode)

    assert report == BackupSectionReport(created=2, details={"skipped_existing": 0})
    assert {name: await _row(name) for name in rows} == rows


async def test_skip_leaves_a_row_that_stands_whatever_its_entry_names():
    await _made("status", tools=["relay"])

    report = await _imported({"status": _entry(tools=["other"], test_token="aaaaaaaa")})

    assert report == BackupSectionReport(details={"skipped_existing": 1})
    assert await _row("status") == PublicationSettingsRow(PublicationSettings(tools=["relay"]))


async def test_overwrite_replaces_a_row_that_stands_whole():
    await _made("status", tools=["relay"], domain="status.example")
    await _under_test("status")

    report = await _imported({"status": _entry(tools=["other"])}, "overwrite")

    assert report == BackupSectionReport(updated=1, details={"skipped_existing": 0})
    assert await _row("status") == PublicationSettingsRow(PublicationSettings(tools=["other"]))


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        (_entry(test_token="aaaaaaaa"), "none of its versions has the test token 'aaaaaaaa'"),
        (_entry(domain="held.example"), "held.example is the custom domain of another publication."),
        (_entry(tools="relay"), "tools: Input should be a valid list"),
        (_entry(owner="alice"), "unknown field owner"),
        ("relay", "Input should be a valid dictionary or instance of _SettingsEntry"),
    ],
    ids=["a-token-of-no-version", "a-domain-held", "a-wrong-type", "a-field-too-many", "no-mapping"],
)
@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_refused_entry_leaves_its_publication_the_defaults_and_the_rest_restore(
    entry: Any, refusal: str, mode: BackupMode
):
    await _made("events", domain="held.example")
    await _made("other")
    await _made("status")

    report = await _imported({"status": entry, "other": _entry(tools=["relay"])}, mode)

    assert report.errors == [f"publication 'status': {refusal}"]
    assert (report.created, report.updated, report.skipped) == (1, 0, 1)
    assert await _row("status") == _DEFAULTS
    assert (await _row("other")).settings.tools == ["relay"]


async def test_an_entry_whose_publication_does_not_stand_is_refused():
    report = await _imported({"gone": _entry(tools=["relay"])})

    assert report.errors == ["publication 'gone': no such publication"]
    assert (report.created, report.skipped) == (0, 1)
