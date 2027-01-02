"""Tool runs as a caller drives them over HTTP: one run at ``api:tools`` to its whole answer, its result or its
refusal, and a detached one submitted, its run view waited for to a status, to a terminal, or to its result, or run
to its result in one call."""

from __future__ import annotations

from typing import Any

from tai42_e2e.httpapi import refusal_of
from tai42_e2e_waiting import wait_for_async

_TERMINAL = {"succeeded", "failed"}

_RUN_TOOL = "/api/run-tool"


def _tool_call_body(tool_name: str, arguments: dict[str, Any], subject: dict[str, str] | None = None) -> dict[str, Any]:
    """The body both tool doors take: ``subject`` only when given."""
    body: dict[str, Any] = {"tool_name": tool_name, "arguments": arguments}
    if subject is not None:
        body["subject"] = subject
    return body


async def run_answer(
    api: Any,
    tool_name: str,
    arguments: dict[str, Any],
    subject: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run ``tool_name`` at ``api:tools``, under ``subject`` when given, and return the whole run answer;
    ``timeout`` overrides the client's read timeout for this call."""
    return await api.post(_RUN_TOOL, json=_tool_call_body(tool_name, arguments, subject), timeout=timeout)


async def run_result(
    api: Any,
    tool_name: str,
    arguments: dict[str, Any],
    subject: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> Any:
    """Run ``tool_name`` at ``api:tools``, under ``subject`` when given, and return its result; ``timeout`` as
    :func:`run_answer` takes it."""
    outcome = await run_answer(api, tool_name, arguments, subject, timeout=timeout)
    assert outcome["kind"] == "result", outcome
    return outcome["result"]


async def run_refused(api: Any, tool_name: str, **arguments: Any) -> tuple[int, str]:
    """The status and the text ``api:tools`` answers a run of ``tool_name`` with."""
    return await refusal_of(api, "POST", _RUN_TOOL, json=_tool_call_body(tool_name, arguments))


async def submit(api: Any, tool_name: str, arguments: dict[str, Any], subject: dict[str, str] | None = None) -> str:
    """Submit ``tool_name`` as a detached run, under ``subject`` when given, and return its run id."""
    submitted = await api.post("/api/tool-runs", json=_tool_call_body(tool_name, arguments, subject), expect=202)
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


async def run_detached(api: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
    """Run ``tool_name`` as a detached run and return its result, failing at once on a failed run: a member's way to
    run a tool, the one-shot run at ``POST /api/run-tool`` being administrators' alone."""
    return (await await_succeeded(api, await submit(api, tool_name, arguments)))["result"]


__all__ = [
    "await_result",
    "await_status",
    "await_succeeded",
    "await_terminal",
    "run_answer",
    "run_detached",
    "run_refused",
    "run_result",
    "submit",
]
