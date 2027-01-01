"""The ``media_formats`` backup section out of and into a REAL Postgres, through the import operation.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.media_formats import MediaConversionDeclare

from tai42_skeleton.app import instance
from tai42_skeleton.media_formats.store import declare_conversion, every_conversion
from tai42_skeleton.operations.backup import import_backup

from ._own_from_format import pdf, remove_conversions_from

__all__ = ["pdf"]

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("writer_exit_edge", "app")]

type _Mode = Literal["skip", "overwrite"]

_TEXT = "text/plain"
_LISTS = (None, "alice", "bob")


@pytest.fixture
def app() -> Iterator[None]:
    with tai42_app.bound(instance.build_app()):
        yield


async def _declare(owner: str | None, from_format: str, tool: str, *, file_argument: str = "source") -> None:
    declared = MediaConversionDeclare(from_format=from_format, to_format=_TEXT, tool=tool)
    assert await declare_conversion(owner, declared, file_argument=file_argument, declared_by=owner or "root")


async def _exported(from_format: str) -> list[dict[str, Any]]:
    """The section's rows of ``from_format``: other tests' rows may stand in the database."""
    rows = await tai42_app.backup.export_section("media_formats")
    return [row for row in rows if row["from_format"] == from_format]


async def _imported(rows: list[dict[str, Any]], mode: _Mode) -> BackupSectionReport:
    document = {"version": 1, "sections": {"media_formats": rows}}
    return (await import_backup(document, ["media_formats"], mode)).sections["media_formats"]


async def _standing(from_format: str) -> dict[tuple[str | None, str], tuple[str, bool]]:
    """Each conversion's argument and whether it is the default, by its list and its tool."""
    return {
        (row.owner, row.tool): (row.file_argument, row.is_default)
        for row in await every_conversion()
        if row.from_format == from_format
    }


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_backup_restored_where_none_stands_gives_back_every_list(pdf: str, mode: _Mode) -> None:
    for owner in _LISTS:
        for tool in ("reader", "scan"):
            await _declare(owner, pdf, tool)
    before = await _exported(pdf)
    assert [(row["owner"], row["tool"], row["is_default"]) for row in before] == [
        (owner, tool, tool == "reader") for owner in _LISTS for tool in ("reader", "scan")
    ]
    await remove_conversions_from(pdf)

    report = await _imported(before, mode)

    assert report == BackupSectionReport(created=6, details={"skipped_existing": 0})
    assert await _exported(pdf) == before


@pytest.mark.parametrize("owner", _LISTS)
@pytest.mark.parametrize(
    ("mode", "counts", "standing"),
    [
        ("skip", (1, 0, 1), {"reader": ("other", False), "kept": ("source", True), "scan": ("source", False)}),
        ("overwrite", (1, 1, 0), {"reader": ("source", True), "kept": ("source", False), "scan": ("source", False)}),
    ],
)
async def test_what_stands_follows_the_mode_and_nothing_is_removed(
    pdf: str,
    owner: str | None,
    mode: _Mode,
    counts: tuple[int, int, int],
    standing: dict[str, tuple[str, bool]],
) -> None:
    for tool in ("reader", "scan"):
        await _declare(owner, pdf, tool)
    backup = await _exported(pdf)
    await remove_conversions_from(pdf)
    await _declare(owner, pdf, "kept")
    await _declare(owner, pdf, "reader", file_argument="other")

    report = await _imported(backup, mode)

    assert (report.created, report.updated, report.details["skipped_existing"]) == counts
    assert report.errors == []
    assert await _standing(pdf) == {(owner, tool): row for tool, row in standing.items()}
