"""The runs index as a caller lists it over HTTP: one page of its rows, and one run's row waited for."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.waiting import wait_for_async


async def listed(api: ApiClient, **query: str | int) -> list[dict[str, Any]]:
    """The runs-index rows ``api``'s caller lists under ``query``, one page of up to 200 unless ``query`` sizes it."""
    return (await api.get(f"/api/runs?{urlencode({'page_size': 200, **query})}"))["items"]


async def row_of(api: ApiClient, run_id: str, *, ended: bool = False) -> dict[str, Any]:
    """The whole row ``run_id`` names as ``api``'s caller lists it, once the list serves it, and, with ``ended``, once
    the row records the run's end."""

    async def served() -> dict[str, Any] | None:
        rows = [row for row in await listed(api) if row.get("runId") == run_id and (not ended or row.get("endedAt"))]
        return rows[0] if rows else None

    awaited = f"run {run_id!r} ended" if ended else f"run {run_id!r}"
    return await wait_for_async(served, deadline=30.0, message=f"the runs index never listed {awaited}")


__all__ = ["listed", "row_of"]
