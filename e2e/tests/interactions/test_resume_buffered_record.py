"""A dispatch that ends on a ``ResumeBuffered`` is recorded parked, and its binding updates do not apply.

A ``ResumeBuffered`` is what a resume that answered one ask of several returns: the step's other
asks are still open, so the run stays parked. ``e2e_resume_buffered`` (a tool that declares it can
pause) returns one when called with ``buffer`` set, else a plain result. A registered preset over
it carries a state binding whose update writes the call's ``mark`` onto the subject record named
by the call's ``key``.

Over the real MCP door:

* the control call (a plain result) answers normally, its update writes the record, and the runs
  index records the run ``success``;
* the buffered call on the same subject answers the reserved resume-buffered marker (not an
  error), the record keeps the control's ``mark`` (no update applied), and ``GET /api/runs``
  records the run ``parked`` with ``interactionId`` null (a fresh dispatch carries no resume
  origin, and the still-open ids are not a park of its own).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.runs_index import listed
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state, record_path

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:states", "kind:versioning", "probe-tools", "topology:replicas"),
]

_TOOL = "e2e_resume_buffered"
_RESUME_BUFFERED_MARKER_KEY = "tai42:resume_buffered"


async def test_a_resume_buffered_dispatch_over_mcp_records_parked_and_applies_no_update(
    async_park_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = async_park_stack.api()
    state = uniq("buffered")
    preset = uniq("buffered-preset")
    key = uniq("subject")

    await declare_state(api, state, "thread", {"mark": {"type": "string"}})
    await api.post(
        "/api/presets",
        json={
            "name": preset,
            "base_tool": _TOOL,
            "description": "a pausing tool under a state binding",
            "fixed_kwargs": {"remaining_ids": ["open-1", "open-2"]},
            "state_binding": {
                "states": [
                    {
                        "state": state,
                        "subject_expr": {
                            "content": '{target_kind: "agent", target_name: "relay", kind: "thread", key: .key}'
                        },
                        "updates": [{"jq": {"content": '[{op: "set", path: ["mark"], value: $input.mark}]'}}],
                    }
                ]
            },
        },
    )

    async with async_park_stack.mcp() as mcp:
        control = await mcp.call_tool(preset, {"key": key, "mark": "control", "buffer": False}, raise_on_error=False)
        buffered = await mcp.call_tool(preset, {"key": key, "mark": "buffered", "buffer": True}, raise_on_error=False)

    assert control.is_error is False, control.content
    assert buffered.is_error is False, buffered.content
    assert buffered.structured_content == {_RESUME_BUFFERED_MARKER_KEY: {"remaining_ids": ["open-1", "open-2"]}}

    # The control's update wrote the record; the buffered call's update did not apply.
    subject = {"target_kind": "agent", "target_name": "relay", "kind": "thread", "key": key}
    record: Any = await api.get(record_path(state, subject))
    assert record["data"] == {"mark": "control"}

    async def both_rows_terminal() -> bool:
        return bool(await listed(api, preset=preset, outcome="success")) and bool(
            await listed(api, preset=preset, outcome="parked")
        )

    await wait_for_async(both_rows_terminal, deadline=30.0, message="the runs index never recorded both terminals")
    [succeeded] = await listed(api, preset=preset, outcome="success")
    [parked] = await listed(api, preset=preset, outcome="parked")
    assert succeeded["interactionId"] is None
    assert parked["interactionId"] is None
    assert parked["endedAt"] is not None
