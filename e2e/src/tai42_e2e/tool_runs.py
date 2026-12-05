"""Detached tool runs as a caller drives them over HTTP: one submitted, and its run view waited for to a status, to a
terminal, or to its result."""

from __future__ import annotations

from typing import Any

from tai42_e2e.waiting import wait_for_async

_TERMINAL = {"succeeded", "failed"}


async def submit(api: Any, tool_name: str, arguments: dict[str, Any], subject: dict[str, str] | None = None) -> str:
    """Submit ``tool_name`` as a detached run, under ``subject`` when given, and return its run id."""
    body: dict[str, Any] = {"tool_name": tool_name, "arguments": arguments}
    if subject is not None:
        body["subject"] = subject
    submitted = await api.post("/api/tool-runs", json=body, expect=202)
    return submitted["run_id"]


async def await_status(api: Any, run_id: str, status: str, *, deadline: float = 20.0) -> dict[str, Any]:
    """Poll ``run_id`` until it reaches ``status`` and return the run view."""

    async def reached() -> dict[str, Any] | None:
        view = await api.get(f"/api/tool-runs/{run_id}")
        return view if view["status"] == status else None

    return await wait_for_async(reached, deadline=deadline, message=f"run {run_id} never reached {status}")


async def await_succeeded(api: Any, run_id: str, *, deadline: float = 20.0) -> dict[str, Any]:
    """Poll ``run_id`` until it succeeds and return the run view, failing at once on a failed run."""

    async def succeeded() -> dict[str, Any] | None:
        view = await api.get(f"/api/tool-runs/{run_id}")
        assert view["status"] != "failed", view
        return view if view["status"] == "succeeded" else None

    return await wait_for_async(succeeded, deadline=deadline, message=f"run {run_id} never succeeded")


async def await_terminal(api: Any, run_id: str, *, deadline: float = 20.0) -> dict[str, Any]:
    """Poll ``run_id`` until it reaches a terminal (succeeded/failed) and return the run view."""

    async def reached() -> dict[str, Any] | None:
        view = await api.get(f"/api/tool-runs/{run_id}")
        return view if view["status"] in _TERMINAL else None

    return await wait_for_async(reached, deadline=deadline, message=f"run {run_id} never reached a terminal")


async def await_result(api: Any, run_id: str, *, deadline: float = 20.0) -> Any:
    """Poll ``run_id`` to ``succeeded`` and return its result payload."""
    view = await await_status(api, run_id, "succeeded", deadline=deadline)
    return view["result"]


__all__ = ["await_result", "await_status", "await_succeeded", "await_terminal", "submit"]
