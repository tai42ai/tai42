"""The hook-runs index as a caller lists it over HTTP: one topic's kept hook runs, its first run held as failed waited
for, and its runs gone waited for."""

from __future__ import annotations

from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.waiting import wait_for_async


async def listed(api: ApiClient, topic: str, *, status: str | None = None) -> list[dict[str, Any]]:
    """The hook runs on ``topic`` in one page of up to 200 of the deployment-wide index, narrowed to ``status`` when
    given."""
    query = "page_size=200" if status is None else f"status={status}&page_size=200"
    page = await api.get(f"/api/hook-runs?{query}")
    return [run for run in page["items"] if run["topic"] == topic]


async def failed_run(api: ApiClient, topic: str, *, deadline: float = 30.0) -> dict[str, Any]:
    """The first hook run on ``topic`` the index holds as failed, once it does."""

    async def failed() -> dict[str, Any] | None:
        runs = await listed(api, topic, status="failed")
        return runs[0] if runs else None

    return await wait_for_async(failed, deadline=deadline, message=f"no hook run on {topic} was held as failed")


async def gone(api: ApiClient, topic: str, *, deadline: float = 30.0) -> None:
    """Wait until the index lists no hook run on ``topic``."""

    async def emptied() -> bool:
        return not await listed(api, topic)

    await wait_for_async(emptied, deadline=deadline, message=f"the hook run on {topic} was never finished")


__all__ = ["failed_run", "gone", "listed"]
