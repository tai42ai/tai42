"""A tool that parks without declaring it can pause is refused by name on every door.

``e2e_undeclared_park`` is registered WITHOUT ``tai42/pauses`` and returns the
``SuspendedInteraction`` of a real async ``ask``. The platform refuses that park signal loudly,
naming the tool, wherever it is recognised:

* the synchronous run-tool door (``POST /api/run-tool``) answers 501;
* the MCP ``tools/call`` edge answers a tool error;
* ``e2e_client_tool_call`` run at the run-tool door, calling ``e2e_undeclared_park_chain`` (a
  pausing ``chain`` branch whose body dispatches the undeclared tool) through its client-tool
  handle as an in-process agent engine does: the refusal leaves the call raw, so the door answers
  501 (a model-visible ``ClientToolError`` would answer 500).

Each leg reads the fixture's own record to prove the ``ask`` fired exactly once — the refusal
happens after the body ran, and nothing re-runs it. Over ``seams_stack``: the probe tools with
the undeclared parking probe's ``chain`` branch, and the seams fixture's client-tool probe.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:interactions",
    "probe-tools",
    "store:redis",
    "setting:tai42_e2e_fixtures.seams",
    "setting:extension:chain",
)

_UNDECLARED = "e2e_undeclared_park"
_REFUSAL = f"tool {_UNDECLARED!r} returned a park signal but does not declare that it can pause"
# Far enough out that no expiry reaper resolves the refused park while a leg reads it.
_EXPIRY_SECONDS = 3600.0


def _ask_fired_once(stack: TaiStack, question: str) -> None:
    fired = stack.records(f"undeclared_park:{question}")
    assert len(fired) == 1, f"the undeclared tool's ask did not fire exactly once: {fired}"


async def test_run_tool_door_refuses_an_undeclared_park(seams_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    question = uniq("question")
    body: Any = await seams_stack.api().post(
        "/api/run-tool",
        json={"tool_name": _UNDECLARED, "arguments": {"question": question, "expiry_seconds": _EXPIRY_SECONDS}},
        expect=501,
    )
    assert _REFUSAL in json.dumps(body), f"the run-tool door's refusal did not name the tool: {body}"
    _ask_fired_once(seams_stack, question)


async def test_mcp_edge_refuses_an_undeclared_park(seams_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    question = uniq("question")
    async with seams_stack.mcp() as mcp:
        result = await mcp.call_tool(
            _UNDECLARED,
            {"question": question, "expiry_seconds": _EXPIRY_SECONDS},
            raise_on_error=False,
        )
    assert result.is_error, f"the MCP edge returned an undeclared park: {result.data}"
    text = " ".join(getattr(part, "text", "") for part in result.content)
    assert _REFUSAL in text, f"the MCP edge's refusal did not name the tool: {text}"
    _ask_fired_once(seams_stack, question)


async def test_client_tool_call_of_a_pausing_branch_is_refused_at_the_run_tool_door(
    seams_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question = uniq("question")
    body: Any = await seams_stack.api().post(
        "/api/run-tool",
        json={
            "tool_name": "e2e_client_tool_call",
            "arguments": {
                "target": f"{_UNDECLARED}_chain",
                "arguments": {
                    "question": question,
                    "expiry_seconds": _EXPIRY_SECONDS,
                    "jq_expression": {"content": "{}"},
                    "next_tool_name": "e2e_echo",
                },
            },
        },
        expect=501,
    )
    assert _REFUSAL in json.dumps(body), f"the run-tool door's refusal did not name the tool: {body}"
    _ask_fired_once(seams_stack, question)
