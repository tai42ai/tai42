"""The one delete of a checkpoint thread: its every checkpoint and pending write, on the saver its caller names.

A checkpoint written while ``adelete_thread`` runs survives that call, so the delete repeats until the saver
lists none of the thread, at most ``_MAX_DELETE_ROUNDS`` rounds. That listing asks only whether a checkpoint
is there, so a thread that lacks a shared value is deleted like any other.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Final, cast

from tai42_kit.llm.checkpoint.reads import presence_read

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from langgraph.checkpoint.base import BaseCheckpointSaver

_MAX_DELETE_ROUNDS: Final = 100


class CheckpointThreadNotClearedError(RuntimeError):
    """A thread still holds checkpoints after every delete round."""


class CheckpointDeleteNotSupportedError(RuntimeError):
    """The provider's saver does not implement ``adelete_thread``."""


async def delete_checkpoint_thread(saver: BaseCheckpointSaver, thread_id: str, *, provider: str) -> None:
    """Delete ``thread_id`` from ``saver``, a saver of the checkpoint provider ``provider``.

    Raises :class:`CheckpointDeleteNotSupportedError` where the saver raises ``NotImplementedError`` for the
    delete, and :class:`CheckpointThreadNotClearedError` where the thread survives every round.
    """
    config: Any = {"configurable": {"thread_id": thread_id}}
    for _ in range(_MAX_DELETE_ROUNDS):
        try:
            await saver.adelete_thread(thread_id)
        except NotImplementedError as exc:
            raise CheckpointDeleteNotSupportedError(
                f"checkpoint provider {provider!r} exposes no adelete_thread, so a conversation "
                "thread's memory cannot be forgotten on it"
            ) from exc
        listed = cast("AsyncGenerator[Any]", saver.alist(config, limit=1))
        with presence_read():
            async with aclosing(listed) as tuples:
                remaining = await anext(tuples, None) is not None
        if not remaining:
            return
    raise CheckpointThreadNotClearedError(
        f"thread {thread_id} still holds checkpoints after {_MAX_DELETE_ROUNDS} delete rounds"
    )
