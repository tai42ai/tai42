"""An HTTP index's first page as a caller lists it, its rows keyed by one of their fields."""

from __future__ import annotations

from typing import Any

from tai42_e2e.httpapi import ApiClient


async def listed_rows(api: ApiClient, path: str, *, key: str = "name") -> dict[str, dict[str, Any]]:
    """The rows ``api``'s caller lists on the first page of the index at ``path``, keyed by each row's ``key``."""
    return {row[key]: row for row in (await api.get(path))["items"]}


__all__ = ["listed_rows"]
