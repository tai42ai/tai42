"""The synchronous answer wait for an interaction question.

Block for the reply on a fresh connection within the remaining budget, prune on cancel/timeout, and
return the :class:`~tai42_contract.interactions.AskAnswer` (a sensitive answer wrapped) with the
answering message's medium id, or raise the timeout.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.channels.settle import settle_channel_delivery
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.tools.turn_budget import mark_parked_question

from .delivery import prune
from .errors import InteractionTimeoutError, no_answer_text
from .timing import DeadlineWindow


@dataclass(frozen=True)
class ReceivedAnswer:
    """An answer the wait received: what the asker gets, and the medium id of the message that answered.

    ``medium_message_id`` is ``None`` when the answer came from no message.
    """

    answer: AskAnswer
    medium_message_id: str | None


async def await_answer(
    store: InteractionStore,
    window: DeadlineWindow,
    *,
    interaction_id: str,
    group: str,
    reply_key: str,
    question: str,
    sensitive: bool,
    channel: str | None,
    recipient: str | None,
) -> ReceivedAnswer:
    """Block on the reply list ``reply_key`` within what is LEFT of the budget after delivery.

    Uses the same monotonic ``deadline`` the delivery attempts ran against. Returns the answer, the
    message the answering reply quoted and the answer's ``params`` as one :class:`AskAnswer`: a
    ``sensitive`` answer wrapped in ``SecretValue``; ``reply_to`` resolved from the ask's
    conversation thread when the reply quoted a message, else ``None``. Alongside it, the medium
    id of the answering message, for the caller that holds the question open. On timeout or cancel
    the question is pruned (else it inflates the group count and stays claimable by a late
    callback); a timeout then raises ``InteractionTimeoutError`` naming which of the three end
    states the question reached. A timeout that pruned the question settles its delivery on
    ``channel`` to ``recipient`` ``expired`` first; a cancel that pruned it settles ``withdrawn``.
    """
    loop = asyncio.get_running_loop()
    # Redis BLPOP reads its timeout at 1ms resolution and a 0/negative timeout as
    # "block forever", so a sub-millisecond remainder degrades to 0 = block-forever too
    # — anything below 1ms skips the wait entirely and takes the timeout path directly.
    remaining = window.deadline - loop.time()
    if remaining < 0.001:
        response = None
    else:
        try:
            # Strip the socket read timeout on this connection only: the BLPOP blocks
            # legitimately for the remaining wait, so a blanket read timeout would kill
            # it. The store wraps the BLPOP in an outer wait_for (the passed timeout +
            # grace) instead, so a black-holed redis still fails loudly. Block on a
            # dedicated connection: pinning one from the shared pool would starve other
            # concurrent ask calls once the pool is drained.
            from tai42_skeleton.interactions import helper

            reply_redis = helper.interactions_settings().redis.model_copy(update={"socket_timeout": None})
            async with helper.client_ctx(RedisClient, reply_redis, fresh=True) as reply_conn:
                response = await store.wait_for_reply(
                    reply_conn, reply_key, remaining, helper.interactions_settings().blocking_grace_seconds
                )
        except asyncio.CancelledError as exc:
            # Prune on cancel so an abandoned question does not inflate the group count /
            # open index. The status gate makes the cancelled-after-answer race a no-op.
            # A cleanup failure propagates (chained on the CancelledError context).
            mark_parked_question(exc, interaction_id, question, sensitive)
            if await prune(store, interaction_id, group) == "pruned":
                await settle_channel_delivery(
                    channel=channel, recipient=recipient, interaction_id=interaction_id, end="withdrawn"
                )
            raise
    if response is None:
        # Timeout: prune first, else the abandoned question inflates the group count
        # until the idle TTL and stays claimable by a late callback. The prune result
        # names which of the three end states the question reached.
        result = await prune(store, interaction_id, group)
        if result == "pruned":
            await settle_channel_delivery(
                channel=channel, recipient=recipient, interaction_id=interaction_id, end="expired"
            )
            raise InteractionTimeoutError(no_answer_text(window.budget, interaction_id))
        if result == "answered":
            raise InteractionTimeoutError(
                f"ask timed out after {window.budget}s; an answer was recorded after the budget "
                f"and was not returned (interaction {interaction_id})"
            )
        if result == "withdrawn":
            raise InteractionTimeoutError(
                f"ask timed out after {window.budget}s; the question was withdrawn after the budget "
                f"(interaction {interaction_id})"
            )
        raise InteractionTimeoutError(
            f"ask timed out after {window.budget}s; the question record was already gone "
            f"(expired or pruned elsewhere) and no answer was returned (interaction {interaction_id})"
        )
    reply_to = (
        None
        if response.reply_to_medium_message_id is None
        else await resolve_ask_reply_to(interaction_id, response.reply_to_medium_message_id)
    )
    # A sensitive answer is handed back wrapped so it cannot leak through a repr, a log
    # line, or a JSON dump — the caller reveals it deliberately.
    answer = SecretValue(response.answer) if sensitive else response.answer
    return ReceivedAnswer(
        answer=AskAnswer(answer=answer, reply_to=reply_to, params=response.params),
        medium_message_id=response.medium_message_id,
    )
