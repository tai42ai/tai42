"""Probes that answer only after a hold.

``e2e_run_then_hold`` runs a tool; run as a backend job, the hold keeps the job running after the
tool it ran has returned, so a test can observe what the fleet does between a change made inside a
job and that job's answer. ``e2e_ask_then_hold`` asks its user a question and waits for the answer;
run as a conversation turn, the hold keeps the turn working after the answer, so a test can observe
what the turn shows its user while it owes the reply.
"""

from __future__ import annotations

import asyncio

from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.tools.ask_results import answered

# The longest hold a call may ask for, so a mis-scripted test cannot hold a job for long.
_MAX_HOLD_SECONDS = 60.0


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_run_then_hold(tool_name: str, arguments: dict[str, object], seconds: float) -> object:
    """Run the tool ``tool_name`` with ``arguments``, then hold ``seconds`` (at most 60) and answer its result."""
    if seconds > _MAX_HOLD_SECONDS:
        raise ValueError(f"e2e_run_then_hold bound exceeded: {seconds} > {_MAX_HOLD_SECONDS} seconds")
    result = await tai42_app.tools.run_tool(tool_name, arguments)
    await asyncio.sleep(seconds)  # noqa: TID251 — the observed hold, bounded above
    return result


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_ask_then_hold(question: str, channel: str, recipient: str, seconds: float) -> dict:
    """Ask ``question`` over ``channel`` to ``recipient``, blocking until it is answered, then hold
    ``seconds`` (at most 60) and return ``{"result": {"answer": <the answer>}}``."""
    if seconds > _MAX_HOLD_SECONDS:
        raise ValueError(f"e2e_ask_then_hold bound exceeded: {seconds} > {_MAX_HOLD_SECONDS} seconds")
    answer = answered(await tai42_app.interactions.ask(question, channel=channel, recipient=recipient)).answer
    await asyncio.sleep(seconds)  # noqa: TID251 — the observed hold, bounded above
    return {"result": {"answer": answer}}
