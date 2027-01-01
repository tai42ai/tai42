"""The ``media_formats`` backup section: what it carries, what its report counts, and the row it refuses alone."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.media_formats import MediaConversionRecord

from tai42_skeleton.media_formats import backup
from tai42_skeleton.media_formats.backup import export_media_formats, import_media_formats
from tai42_skeleton.media_formats.store import RestoreConversionOutcome

_EVERYONES = {
    "from_format": "application/pdf",
    "to_format": "text/plain",
    "owner": None,
    "tool": "reader",
    "file_argument": "source",
    "is_default": True,
    "declared_by": "platform",
    "declared_at": "2020-01-01T00:00:00Z",
}
_OWN = {**_EVERYONES, "owner": "alice", "tool": "scan", "file_argument": "document", "declared_by": "alice"}


def _record(row: dict[str, Any]) -> MediaConversionRecord:
    return MediaConversionRecord(**{**row, "declared_at": datetime(2020, 1, 1, tzinfo=UTC)})


class _Store:
    """The store's two doors the section uses: the rows it reads, and what it was asked to restore."""

    def __init__(self) -> None:
        self.rows: list[MediaConversionRecord] = []
        self.outcomes: list[RestoreConversionOutcome] = []
        self.restored: list[tuple[list[MediaConversionRecord], bool]] = []

    async def every_conversion(self) -> list[MediaConversionRecord]:
        return self.rows

    async def restore_conversions(
        self, conversions: Sequence[MediaConversionRecord], *, overwrite: bool
    ) -> list[RestoreConversionOutcome]:
        self.restored.append((list(conversions), overwrite))
        return self.outcomes


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    stand_in = _Store()
    for name in ("every_conversion", "restore_conversions"):
        monkeypatch.setattr(backup, name, getattr(stand_in, name))
    return stand_in


async def test_the_export_holds_both_kinds_of_list_each_own_conversion_with_its_owner(store: _Store) -> None:
    store.rows = [_record(_EVERYONES), _record(_OWN)]
    assert await export_media_formats() == [_EVERYONES, _OWN]


@pytest.mark.parametrize(("mode", "overwrite"), [("skip", False), ("overwrite", True)])
async def test_the_import_hands_every_conversion_over_with_the_mode(store: _Store, mode: Any, overwrite: bool) -> None:
    store.outcomes = ["created", "created"]
    await import_media_formats([_EVERYONES, _OWN], mode)
    assert store.restored == [([_record(_EVERYONES), _record(_OWN)], overwrite)]


async def test_the_report_counts_each_outcome(store: _Store) -> None:
    store.outcomes = ["created", "updated", "updated", "skipped_existing", "skipped_existing", "skipped_existing"]
    report = await import_media_formats([])
    assert (report.created, report.updated, report.skipped, report.errors) == (1, 2, 0, [])
    assert report.details == {"skipped_existing": 3}


async def test_a_row_that_is_no_conversion_is_refused_alone(store: _Store) -> None:
    store.outcomes = ["created"]
    without_owner = {name: value for name, value in _OWN.items() if name != "owner"}
    refused = [{**_OWN, "to_format": _OWN["from_format"]}, {**_OWN, "from_format": "pdf"}, without_owner, "none"]

    report = await import_media_formats([*refused, _OWN])

    assert store.restored == [([_record(_OWN)], False)]
    assert (report.created, report.skipped) == (1, 4)
    assert [error.partition(":")[0] for error in report.errors] == [f"conversion {place}" for place in (1, 2, 3, 4)]
    assert report.errors[0] == "conversion 1: to_format: Value error, the two formats are the same"
    assert report.errors[2].startswith("conversion 3: owner: ")
