"""A reacting form's own deadline: a reaction still running at it is cut there, not at the deployment's.

The form asks in the inbox alone and its reaction is the scripted one, which waits for an answer no test leaves.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.form_reaction_script import SCRIPTED_FORM_REACTION

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:interactions", "probe-tools", "store:redis"),
]


async def test_a_reaction_is_cut_at_the_deadline_its_form_declares(
    async_park_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = async_park_stack
    async with stack.mcp(port=stack.port_a) as mcp:
        asked = await mcp.call_tool(
            "e2e_reacting_form_ask",
            {
                "question": uniq("question"),
                "channel": None,
                "recipient": None,
                "schema": {"type": "object", "properties": {"tier": {"type": "string"}}},
                "reactions": {"field_changed": ["tier"], "deadline_seconds": 2},
                "expiry_seconds": 3600.0,
                "reaction_tool": SCRIPTED_FORM_REACTION,
            },
        )
    interaction_id = asked.data["interaction_id"]

    refused = await refusal_of(
        stack.api(port=stack.port_a),
        "POST",
        f"/api/interactions/{interaction_id}/react",
        json={"event": {"kind": "field_changed", "field": "tier"}, "values": {"tier": "gold"}},
    )

    assert refused == (502, f"reaction handler {SCRIPTED_FORM_REACTION!r} exceeded the 2.0s deadline")
    assert len(decoded_records(stack, f"form_reaction:{interaction_id}")) == 1
