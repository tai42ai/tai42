"""The owner's display name on the rows the states' and the state templates' doors answer."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.access_control.management import principal_display_names, shown_principal_name

__all__ = ["with_owner_name", "with_owner_names"]


async def with_owner_names(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows``, each with the display name of its ``owner``, or the owner's id where it has no principal row."""
    if not rows:
        return []
    names = await principal_display_names()
    return [{**row, "owner_display_name": names.get(row["owner"], row["owner"])} for row in rows]


async def with_owner_name(row: dict[str, Any]) -> dict[str, Any]:
    """The one ``row`` as :func:`with_owner_names` answers it."""
    return {**row, "owner_display_name": await shown_principal_name(row["owner"])}
