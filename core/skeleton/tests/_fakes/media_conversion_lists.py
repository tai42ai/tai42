"""The lists of media conversions held in memory, served to the operations in place of the store."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.media_formats import MediaConversionDeclare, MediaConversionRecord

from tai42_skeleton.media_formats.store import DefaultConversions
from tai42_skeleton.operations import media_formats as ops

PDF, CSV, TEXT = "application/pdf", "text/csv", "text/plain"


class ConversionLists:
    """Every list's conversions in the order declared, and the owners each read of the defaults asked for."""

    def __init__(self) -> None:
        self.rows: list[MediaConversionRecord] = []
        self.defaults_read: list[set[str]] = []

    def hold(self, owner: str | None, tool: str, *, from_format: str = PDF, is_default: bool = True) -> None:
        """Hold ``tool`` for ``from_format`` to Text in ``owner``'s list."""
        self.rows.append(
            MediaConversionRecord(
                owner=owner,
                from_format=from_format,
                to_format=TEXT,
                tool=tool,
                file_argument="document",
                is_default=is_default,
                declared_by=owner or "platform",
                declared_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=len(self.rows)),
            )
        )

    def of(self, owner: str | None) -> list[tuple[str, bool]]:
        """Each tool of ``owner``'s list with whether it is its pair's default."""
        return [(row.tool, row.is_default) for row in self.rows if row.owner == owner]

    def _pair(self, owner: str | None, from_format: str, to_format: str) -> list[MediaConversionRecord]:
        return [
            row for row in self.rows if (row.owner, row.from_format, row.to_format) == (owner, from_format, to_format)
        ]

    async def list_conversions(self, owner: str | None) -> list[MediaConversionRecord]:
        return [row for row in self.rows if row.owner is None] + [
            row for row in self.rows if row.owner is not None and row.owner == owner
        ]

    async def read_defaults(self, owners: Collection[str]) -> DefaultConversions:
        self.defaults_read.append(set(owners))
        return DefaultConversions(
            {
                (row.owner, row.from_format, row.to_format): row
                for row in self.rows
                if row.is_default and (row.owner is None or row.owner in owners)
            }
        )

    async def declare_conversion(
        self, owner: str | None, declared: MediaConversionDeclare, *, file_argument: str, declared_by: str
    ) -> MediaConversionRecord | None:
        others = self._pair(owner, declared.from_format, declared.to_format)
        if any(row.tool == declared.tool for row in others):
            return None
        stored = MediaConversionRecord(
            owner=owner,
            from_format=declared.from_format,
            to_format=declared.to_format,
            tool=declared.tool,
            file_argument=file_argument,
            is_default=not others,
            declared_by=declared_by,
            declared_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=len(self.rows)),
        )
        self.rows.append(stored)
        if declared.make_default:
            return await self.set_default_conversion(owner, declared.from_format, declared.to_format, declared.tool)
        return stored

    async def set_default_conversion(
        self, owner: str | None, from_format: str, to_format: str, tool: str
    ) -> MediaConversionRecord | None:
        pair = self._pair(owner, from_format, to_format)
        if all(row.tool != tool for row in pair):
            return None
        self.rows = [
            row.model_copy(update={"is_default": row.tool == tool}) if row in pair else row for row in self.rows
        ]
        return next(row for row in self._pair(owner, from_format, to_format) if row.tool == tool)

    async def remove_conversion(self, owner: str | None, from_format: str, to_format: str, tool: str) -> bool:
        kept = [row for row in self.rows if row not in self._pair(owner, from_format, to_format) or row.tool != tool]
        removed = len(kept) < len(self.rows)
        self.rows = kept
        return removed


@pytest.fixture
def conversion_lists(monkeypatch: pytest.MonkeyPatch) -> ConversionLists:
    """The lists, empty, behind the operations of a deployment with a database."""
    lists = ConversionLists()
    for name in (
        "list_conversions",
        "read_defaults",
        "declare_conversion",
        "set_default_conversion",
        "remove_conversion",
    ):
        monkeypatch.setattr(ops, name, getattr(lists, name))
    monkeypatch.setattr(ops, "component_store_configured", lambda _component: True)
    return lists
