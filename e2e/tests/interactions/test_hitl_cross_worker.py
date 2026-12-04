"""A human-in-the-loop ``ask`` blocks its caller on replica A, the
pending interaction is observed and answered via replica B, and the waiter wakes
across workers (Redis blpop/rpush). The first leg raises the ask INSIDE a background
tool run, so its add frame carries the submitting run id as ``origin`` (no
recipient/audience passed, so both keys are absent), and the run reaches its terminal
state on B once answered. The external-callback variant proves the single-use answer
claim (WATCH/MULTI)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.interaction_records import callback_ticket
from tai42_e2e.pending_asks import find_pending
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:interactions", "topology:replicas")


async def test_ask_blocked_on_a_answered_via_b(replicas_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    question = uniq("question")
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)

    # Raise the ask INSIDE a background tool run on A: the supervisor binds the run id
    # as the interaction origin, so the question the run parks on carries it. The submit
    # can race the ~2s boot-time self-resync gate, so poll past a retriable ``reloading``.
    submitted = await api_a.post(
        "/api/tool-runs",
        json={"tool_name": "ask", "arguments": {"question": question}},
        expect=202,
    )
    run_id = submitted["run_id"]

    add = await find_pending(replicas_stack, replicas_stack.port_b, None, question)
    # Attribution rides the add frame: ``origin`` IS the submitting run; no recipient or
    # audience was passed, so both keys are ABSENT (the additive-wire idiom).
    assert add["origin"] == run_id
    assert "recipient" not in add
    assert "audience" not in add

    await api_b.post(f"/api/interactions/{add['interaction_id']}/answer", json={"answer": "yes-from-b"})

    # The parked run woke across workers: its terminal record — carrying the answer —
    # is readable on B.
    async def terminal_on_b() -> dict | None:
        view = await api_b.get(f"/api/tool-runs/{run_id}")
        return view if view["status"] == "succeeded" else None

    view = await wait_for_async(terminal_on_b, deadline=10.0, message="the background ask never reached succeeded on B")
    assert view is not None
    assert "yes-from-b" in json.dumps(view["result"])


@pytest.mark.needs("store:redis", "setting:TAI_PUBLIC_BASE_URL")
async def test_external_callback_answer_is_single_use(replicas_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    question = uniq("question")

    async def ask() -> object:
        # An EXTERNAL-format question mints the callback ticket the public route
        # claims against; the caller blocks on the callback exactly as a text ask
        # blocks on POST /answer.
        async with replicas_stack.mcp(port=replicas_stack.port_a) as mcp:
            result = await mcp.call_tool(
                "ask",
                {
                    "question": question,
                    "answer_format": "external",
                    "link": "https://ext.example/act?cb={callback_url}",
                },
            )
        return result.data.answer

    ask_task = asyncio.create_task(ask())
    try:
        add = await find_pending(replicas_stack, replicas_stack.port_b, None, question)
        interaction_id = add["interaction_id"]
        api_b = replicas_stack.api(port=replicas_stack.port_b)
        # Resolve the ticket for this interaction, then answer via the public
        # callback route twice: first answers, second is an idempotent duplicate.
        ticket = callback_ticket(replicas_stack, interaction_id)
        first = await api_b.request_raw("POST", f"/api/interactions/callback/{ticket}", json={"answer": "once"})
        assert first.status_code == 200
        assert first.json()["data"]["status"] == "answered"
        second = await api_b.request_raw("POST", f"/api/interactions/callback/{ticket}", json={"answer": "twice"})
        assert second.status_code == 200
        assert second.json()["data"]["status"] == "already_answered"
        answer = await asyncio.wait_for(ask_task, timeout=10.0)
    finally:
        if not ask_task.done():
            ask_task.cancel()
    # The waiter woke exactly once, with the FIRST answer.
    assert "once" in json.dumps(answer)
    assert "twice" not in json.dumps(answer)
