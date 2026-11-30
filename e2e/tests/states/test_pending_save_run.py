"""A pending save names the runs-index row of the run it was committed in, on every surface that shows it.

A preset of ``e2e_defer_after_reply`` run through ``/api/run-tool`` defers a preset of
``e2e_deferred_gate`` in a states unit: the save stays outstanding while the gate holds its call, so
``GET /api/state-pending-saves`` lists it with the ``run_id`` of the caller's runs-index row; once the
gate opens the save leaves the outstanding list. The probe needs a live recorded span, so the case
runs on the monitoring stack (opt-in).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "probe-tools",
        "kind:states",
        "kind:monitoring:langfuse",
        "helper:langfuse-server",
        "setting:LANGFUSE_HOST=compose-langfuse",
    ),
]


async def _create_preset(api: ApiClient, name: str, base_tool: str, fixed_kwargs: dict[str, Any]) -> None:
    await api.post(
        "/api/presets",
        json={
            "name": name,
            "base_tool": base_tool,
            "description": "pending save run e2e",
            "fixed_kwargs": fixed_kwargs,
        },
    )


async def _outstanding_save_calling(api: ApiClient, target: str) -> dict[str, Any] | None:
    page = await api.get("/api/state-pending-saves")
    saves = [save for save in page["items"] if any(call["target"] == target for call in save["calls"])]
    return saves[0] if saves else None


async def test_a_pending_save_names_the_runs_index_row_of_its_run(
    monitoring_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = monitoring_stack.api()
    key = uniq("pending-save-run")
    gate = uniq("psgate")
    await _create_preset(api, gate, "e2e_deferred_gate", {"key": key})
    caller = uniq("pscaller")
    await _create_preset(api, caller, "e2e_defer_after_reply", {"target": gate})

    answer = await api.post("/api/run-tool", json={"tool_name": caller, "arguments": {}}, expect=200)
    assert answer["kind"] == "result", answer

    page = await api.get(f"/api/runs?preset={quote(caller, safe='')}")
    [row] = page["items"]
    save = await wait_for_async(
        lambda: _outstanding_save_calling(api, gate),
        deadline=30.0,
        message=f"no outstanding pending save calls {gate!r}",
    )
    try:
        assert save["run_id"] == row["runId"], (save, row)
    finally:
        monitoring_stack.infra.redis.open_gate(key)

    async def left() -> bool:
        return await _outstanding_save_calling(api, gate) is None

    await wait_for_async(left, deadline=30.0, message=f"the pending save calling {gate!r} never left the list")
