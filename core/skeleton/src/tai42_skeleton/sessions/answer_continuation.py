"""The platform's ``session_answer`` continuation: every session ask's end, put on its session's queue.

The machinery runs it at least once for each end of a session's ask — an answer, its expiry, a person's cancel —
bound to the session's own identity, in the context the ask was raised in, whose thread is the session. It writes
the ``answer`` command ``{ask_id, answer, answered_by}`` under the record's row lock, once per ask: a redelivery finds
the command written and writes nothing. The command carries the answer until the holder handed it: its done releases
the answer from its payload.
"""

from __future__ import annotations

from typing import Any, Final

from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.writes import session_write

_ANSWER_WRITTEN_SQL: Final = (
    "SELECT 1 FROM session_commands WHERE session_id = %s AND kind = 'answer' AND payload ->> 'ask_id' = %s"
)


async def session_answer(interaction_id: str, ask_result: Any, answered_by: str) -> None:
    """Put the ask's end on its session's queue as the ``answer`` command, once per ask, then serve the session."""
    context = current_state_context()
    if context is None or context.thread is None:
        raise RuntimeError(f"the session_answer continuation of ask {interaction_id} runs in no session's context")
    session_id = context.thread
    async with session_write() as write:
        await write.lock_record(session_id)
        cursor = await write.execute(_ANSWER_WRITTEN_SQL, (session_id, interaction_id))
        if await cursor.fetchone() is None:
            payload = {"ask_id": interaction_id, "answer": ask_result, "answered_by": answered_by}
            await write.write_command(session_id, "answer", payload)
    await hold_and_serve(session_id)


__all__ = ["session_answer"]
