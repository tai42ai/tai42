"""The rows the baseline writes, on a REAL Postgres: the first conversions of the list for everyone.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_contract.media_formats import MEDIA_FORMAT_LABELS, MediaConversionRecord
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.media_formats.store import every_conversion, remove_conversion, restore_conversions

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


async def _platform_rows() -> list[MediaConversionRecord]:
    return [row for row in await every_conversion() if row.declared_by == "platform"]


@pytest.fixture
async def first_conversions() -> AsyncIterator[list[MediaConversionRecord]]:
    """The conversions the baseline declared; one a test removes is put back after it."""
    require_real_pg("the baseline's rows and its one application")
    reset_all_settings()
    await apply_platform_chains()
    rows = await _platform_rows()
    yield rows
    await restore_conversions(rows, overwrite=True)


async def test_the_documents_convert_to_text_for_everyone(first_conversions: list[MediaConversionRecord]) -> None:
    assert {MEDIA_FORMAT_LABELS[row.from_format] for row in first_conversions} == {
        "PDF",
        "Word",
        "Excel",
        "PowerPoint",
        "CSV",
    }
    assert len(first_conversions) == 5
    assert {(row.owner, row.to_format, row.tool, row.file_argument, row.is_default) for row in first_conversions} == {
        (None, "text/plain", "document_link_to_text", "source", True)
    }


async def test_a_first_conversion_a_person_removed_is_not_written_again(
    first_conversions: list[MediaConversionRecord],
) -> None:
    removed = first_conversions[0]
    assert await remove_conversion(None, removed.from_format, removed.to_format, removed.tool) is True
    await apply_platform_chains()
    assert await _platform_rows() == first_conversions[1:]
