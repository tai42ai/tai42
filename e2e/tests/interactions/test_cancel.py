"""Cancel: the operator withdraws one pending ask through the REST cancel door, and it ends as an expiry does.

The waiting caller is told the ask was withdrawn, the ask leaves the pending inbox of both replicas, and a later answer
is refused with a 404 at the callback door by its ticket, at the answer door by its id, as is a second cancel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.asks import told_withdrawn, withdrawn_ask_over
from tai42_e2e.interaction_records import callback_ticket
from tai42_e2e.pending_asks import find_pending, is_pending
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:interactions", "topology:replicas", "store:redis", "setting:TAI_PUBLIC_BASE_URL")


async def test_cancel_withdraws_a_pending_ask_and_a_later_answer_is_refused(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    question = uniq("question")

    # An EXTERNAL ask is answered at the callback door by its ticket; the caller blocks on the
    # callback exactly as a text ask blocks on POST /answer.
    ask_task = asyncio.create_task(
        withdrawn_ask_over(
            replicas_stack.mcp(port=replicas_stack.port_a),
            {
                "question": question,
                "answer_format": "external",
                "link": "https://ext.example/act?cb={callback_url}",
            },
        )
    )
    try:
        add = await find_pending(replicas_stack, replicas_stack.port_b, None, question)
        interaction_id = add["interaction_id"]
        ticket = callback_ticket(replicas_stack, interaction_id)
        api_b = replicas_stack.api(port=replicas_stack.port_b)

        # The operator WITHDRAWS the ask through the REST cancel door on replica B.
        cancelled = await api_b.post(f"/api/interactions/{interaction_id}/cancel")
        assert cancelled == {"interaction_id": interaction_id, "status": "cancelled"}

        # Gone from the pending inbox on BOTH replicas — the withdrawal is durable.
        assert not await is_pending(replicas_stack, replicas_stack.port_a, None, question)
        assert not await is_pending(replicas_stack, replicas_stack.port_b, None, question)

        # The caller's wait on replica A ends with the withdrawal, long before the ask's deadline.
        await told_withdrawn(ask_task, interaction_id)

        # The ticket still stands, the ask it names gone: a later answer at the callback door is a 404.
        late_callback = await api_b.request_raw("POST", f"/api/interactions/callback/{ticket}", json={"answer": "late"})
        assert late_callback.status_code == 404

        # The authenticated answer door likewise 404s a withdrawn ask.
        late_answer = await api_b.request_raw(
            "POST", f"/api/interactions/{interaction_id}/answer", json={"answer": "x"}
        )
        assert late_answer.status_code == 404

        # Re-cancel is a clean 404 (the store prune is idempotent; nothing double-torn).
        recancel = await api_b.request_raw("POST", f"/api/interactions/{interaction_id}/cancel")
        assert recancel.status_code == 404
    finally:
        if not ask_task.done():
            ask_task.cancel()
