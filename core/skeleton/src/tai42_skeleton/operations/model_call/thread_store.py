"""A model call's thread in its checkpoint store: the saver, the thread's identity, its checkpoint and its life.

A thread lives in the store of ``checkpoint_provider``, else the deployment's, under its stored name. A call marks it
active as it starts and never finished, since its caller may continue it; a thread minted for one run is marked
finished when the run ends.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from tai42_kit.llm.checkpoint import (
    delete_checkpoint_thread,
    durable_checkpoint_providers,
    keep_checkpoint_thread,
    latest_park_deadline,
    mark_threads_active,
    mark_threads_finished,
)
from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry, configured_store
from tai42_kit.llm.settings import llm_provider_settings

from tai42_skeleton.conversations.target_validators import active_target_candidate_body
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.names import MODEL_CALL_TOOL, stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.thread_lease import held_for_delete
from tai42_skeleton.presets.baked import baked_closest_to_base

logger = logging.getLogger(__name__)


async def thread_saver(provider: str) -> BaseCheckpointSaver[Any]:
    """The saver of the store ``provider`` names, opened once per process by the kit's registry."""
    named, conn_string = configured_store(provider, None)
    return await checkpoint_registry().get_checkpointer(provider=named, conn_string=conn_string)


def retention_bound(provider: str) -> datetime | None:
    """The latest question deadline a pause kept from now on the store ``provider`` names can serve."""
    return latest_park_deadline(provider)


@dataclass(frozen=True)
class CallThread:
    """The thread a call runs on: its store, its stored name, the name its caller gave and the point it runs from.

    ``given`` is ``None`` for a thread minted for the run.
    """

    provider: str
    stored_name: str
    given: str | None
    checkpoint: str | None = None

    @property
    def minted(self) -> bool:
        """Whether the thread was minted for the run, named to no caller."""
        return self.given is None

    @property
    def key(self) -> str:
        """The thread's identity on its checkpoint provider, which its drive lease and its pauses are kept under."""
        return thread_key(self.provider, self.stored_name)

    @property
    def spoken_name(self) -> str:
        """The name an error gives the thread: its caller's, else the stored one."""
        return self.given or self.stored_name

    def can_pause(self) -> bool:
        """Whether the thread's store survives a restart."""
        return self.provider in durable_checkpoint_providers()

    def retention_bound(self) -> datetime | None:
        """The latest question deadline a pause taken now on the thread can serve."""
        return retention_bound(self.provider)


async def refuse_foreign_checkpoint(thread: CallThread) -> None:
    """Refuse a ``checkpoint`` the thread's store holds none of."""
    if thread.checkpoint is None:
        return
    config: Any = {
        "configurable": {"thread_id": thread.stored_name, "checkpoint_ns": "", "checkpoint_id": thread.checkpoint}
    }
    if await (await thread_saver(thread.provider)).aget_tuple(config) is None:
        raise BadRequestError(f"checkpoint {thread.checkpoint} is not a checkpoint of thread {thread.given}")


async def mark_thread_active(thread: CallThread) -> None:
    """Take the thread out of the finished ledger as the call starts on it."""
    await mark_threads_active([thread.stored_name], provider=thread.provider)


async def keep_thread_until(provider: str, stored_name: str, until: datetime) -> None:
    """Keep a paused call's thread until ``until``."""
    await keep_checkpoint_thread(stored_name, until=until, provider=provider)


async def mark_minted_thread_finished(provider: str, stored_name: str) -> None:
    """Mark a thread minted for one run finished, its run having ended: the retention sweep may take it.

    A failed mark is logged and the run's end stands: no caller can name the thread again, and unmarked it is kept as
    any thread is, its waiting retention after its last write in place of the shorter finished one.
    """
    try:
        await mark_threads_finished([stored_name], provider=provider)
    except Exception:
        logger.error(
            "model call: thread %s on %s, its run ended, could not be marked finished; it is kept its waiting "
            "retention",
            stored_name,
            provider,
            exc_info=True,
        )


async def target_thread(target_name: str, principal: str, thread: str) -> CallThread:
    """``principal``'s thread ``thread`` as a dispatch of the model-call target ``target_name`` stores it.

    Its store is the ``checkpoint_provider`` the target's preset chain bakes, else the deployment's.
    """
    body = await active_target_candidate_body("tool", target_name)
    baked = await baked_closest_to_base(body, "checkpoint_provider", MODEL_CALL_TOOL)
    provider = baked if isinstance(baked, str) else llm_provider_settings().checkpoint
    return CallThread(provider=provider, stored_name=stored_thread_name(principal, thread), given=thread)


async def delete_call_thread(thread: CallThread) -> None:
    """Delete ``thread``'s stored conversation through the kit's one delete of a checkpoint thread.

    A drive running on the thread is waited for first, as a later call waits for it; one the delete itself runs inside
    refuses it.
    """
    async with held_for_delete(thread):
        saver = await thread_saver(thread.provider)
        await delete_checkpoint_thread(saver, thread.stored_name, provider=thread.provider)


__all__ = [
    "CallThread",
    "delete_call_thread",
    "keep_thread_until",
    "mark_minted_thread_finished",
    "mark_thread_active",
    "refuse_foreign_checkpoint",
    "retention_bound",
    "target_thread",
    "thread_saver",
]
