"""The synchronous answer wait for an interaction question.

Block for the reply on a fresh connection within the remaining budget, prune on cancel/timeout, and
return the :class:`~tai42_contract.interactions.AskAnswer` (a sensitive answer wrapped), or raise the
timeout or the question's cancel.
"""

from __future__ import annotations

import asyncio

from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import FailureState, note_failure_state, note_person_waited
from tai42_kit.clients.impl.redis import RedisClient, blocking_read_settings

from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.interactions.withdrawal import CANCELLED_CAUSE, ask_withdrawn_text, is_cancel
from tai42_skeleton.tools.turn_budget import mark_parked_question

from .delivery import prune, prune_and_complete
from .errors import InteractionCancelledError, InteractionTimeoutError, no_answer_text
from .timing import DeadlineWindow


async def _complete_settle(store: InteractionStore, interaction_id: str) -> None:
    from tai42_skeleton.interactions import helper

    async with helper.client_ctx(RedisClient, helper.interactions_settings().redis) as conn:
        await complete_owed_settle(conn, store, interaction_id)


async def await_answer(
    store: InteractionStore,
    window: DeadlineWindow,
    *,
    interaction_id: str,
    group: str,
    reply_key: str,
    question: str,
    sensitive: bool,
) -> AskAnswer:
    """Block on the reply list ``reply_key`` within what is LEFT of the budget after delivery.

    Uses the same monotonic ``deadline`` the delivery attempts ran against; an answer already on the
    list is read also where the delivery spent the whole budget. Returns the answer, the
    message the answering reply quoted and the answer's ``params`` as one :class:`AskAnswer`: a
    ``sensitive`` answer wrapped in ``SecretValue``; ``reply_to`` resolved from the ask's
    conversation thread when the reply quoted a message, else ``None``. The settle an answer owes the
    delivering channel is this wait's to complete: before the answer is returned, or where a cancel
    finds it recorded. A question cancelled while this waits raises ``InteractionCancelledError`` at once.

    On timeout or cancel the question is pruned (else it inflates the group count and stays claimable
    by a late callback); a timeout then raises ``InteractionTimeoutError`` naming which end state the
    question reached. A cancel that pruned the question withdrew it before its deadline and
    completes the settle that owes its delivering channel; a timeout prunes at the deadline, which
    owes nothing.
    """
    from tai42_skeleton.interactions import helper

    loop = asyncio.get_running_loop()
    try:
        await note_person_waited()
        # Redis BLPOP serves an answer the list already holds at once, whatever its timeout, so a spent budget
        # still reads the list. It reads its timeout at 1ms resolution and takes 0 as "block forever".
        remaining = max(window.deadline - loop.time(), 0.001)
        # The store wraps the BLPOP in an outer wait_for (the passed timeout + grace), so a
        # black-holed redis still fails loudly.
        reply_redis = blocking_read_settings(helper.interactions_settings().redis)
        async with helper.client_ctx(RedisClient, reply_redis, fresh=True) as reply_conn:
            response = await store.wait_for_reply(
                reply_conn, reply_key, remaining, helper.interactions_settings().blocking_grace_seconds
            )
    except asyncio.CancelledError as exc:
        # Prune on cancel so an abandoned question does not inflate the group count /
        # open index. The status gate makes the cancelled-after-answer race a no-op.
        # A cleanup failure propagates (chained on the CancelledError context).
        mark_parked_question(exc, interaction_id, question, sensitive)
        if await prune_and_complete(store, interaction_id, group) == "answered":
            await _complete_settle(store, interaction_id)
        raise
    if response is None:
        # Timeout: prune first, else the abandoned question inflates the group count
        # until the idle TTL and stays claimable by a late callback. The prune result
        # names which of the three end states the question reached.
        result = await prune(store, interaction_id, group)
        # Its kind says nobody answered, but the tool ran: it asked.
        note_failure_state(FailureState.RAN)
        if result == "pruned":
            raise InteractionTimeoutError(no_answer_text(window.budget, interaction_id))
        if result == "answered":
            raise InteractionTimeoutError(
                f"ask timed out after {window.budget}s; an answer was recorded after the budget "
                f"and was not returned (interaction {interaction_id})"
            )
        raise InteractionTimeoutError(
            f"ask timed out after {window.budget}s; the question record was already gone "
            f"(expired or pruned elsewhere) and no answer was returned (interaction {interaction_id})"
        )
    # The channel's hold ends before the run goes on, so its next question finds the conversation free.
    await _complete_settle(store, interaction_id)
    if is_cancel(response):
        raise InteractionCancelledError(ask_withdrawn_text(interaction_id, CANCELLED_CAUSE))
    reply_to = (
        None
        if response.reply_to_medium_message_id is None
        else await resolve_ask_reply_to(interaction_id, response.reply_to_medium_message_id)
    )
    # A sensitive answer is handed back wrapped so it cannot leak through a repr, a log
    # line, or a JSON dump — the caller reveals it deliberately.
    answer = SecretValue(response.answer) if sensitive else response.answer
    return AskAnswer(answer=answer, reply_to=reply_to, params=response.params)
