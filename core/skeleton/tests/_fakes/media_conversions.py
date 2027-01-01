"""The declared media conversions served from memory to the referee of their tools' names."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime

import pytest
from tai42_contract.media_formats import MediaConversionRecord

from tai42_skeleton.media_formats import referees


def conversion(owner: str | None, tool: str, *, from_format: str = "application/pdf") -> MediaConversionRecord:
    """A conversion to Text by ``tool`` in ``owner``'s own list, ``None`` the list for everyone."""
    return MediaConversionRecord(
        owner=owner,
        from_format=from_format,
        to_format="text/plain",
        tool=tool,
        file_argument="source",
        is_default=True,
        declared_by=owner or "platform",
        declared_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def serve_conversions(monkeypatch: pytest.MonkeyPatch, *conversions: MediaConversionRecord) -> None:
    """Make ``conversions`` every conversion that stands, for the referee."""

    async def conversions_naming(tools: Collection[str]) -> list[MediaConversionRecord]:
        return [each for each in conversions if each.tool in tools]

    monkeypatch.setattr(referees, "conversions_naming", conversions_naming)
