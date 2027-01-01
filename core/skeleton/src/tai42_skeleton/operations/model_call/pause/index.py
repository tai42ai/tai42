"""The model call's pause index: the kit's park index in the operation's namespace, on its own Redis.

The index keys a thread by its checkpoint provider and its stored name, so a pause is the thread's on its provider.
A paused thread is spared by the retention sweep while its pause stands: the live-thread filter of the owner
``model-call`` answers for the provider the sweep names.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from tai42_kit.interactions.park_index import ParkIndex
from tai42_kit.llm.checkpoint import register_live_thread_filter
from tai42_kit.settings import register_settings_reset

from tai42_skeleton.operations.model_call.names import thread_key
from tai42_skeleton.settings.model_call import model_call_redis_settings

PAUSE_NAMESPACE: Final = "model-call:park"

#: The owner name of the model call's live-thread filter.
LIVE_THREAD_OWNER: Final = "model-call"

_index: ParkIndex | None = None


def pause_index() -> ParkIndex:
    """The pause index over the Redis settings current when it was built; a settings reset drops it."""
    global _index
    if _index is None:
        _index = ParkIndex(PAUSE_NAMESPACE, model_call_redis_settings())
    return _index


@register_settings_reset
def _drop_pause_index() -> None:
    global _index
    _index = None


def pause_index_configured() -> bool:
    """Whether the pause index has a Redis to reach; without one a model call cannot pause."""
    return model_call_redis_settings().redis_url is not None


async def threads_with_live_pauses(provider: str, conn_string: str | None, thread_ids: Sequence[str]) -> set[str]:  # noqa: ARG001 - every live-thread filter is told the connection; a pause is found by its provider
    """The stored names among ``thread_ids`` on ``provider`` with a live pause; none where no index is configured."""
    if not pause_index_configured():
        return set()
    keys = {thread_key(provider, thread_id): thread_id for thread_id in thread_ids}
    live = await pause_index().threads_with_live_barriers(list(keys))
    return {keys[key] for key in live}


register_live_thread_filter(LIVE_THREAD_OWNER, threads_with_live_pauses)


__all__ = [
    "LIVE_THREAD_OWNER",
    "PAUSE_NAMESPACE",
    "pause_index",
    "pause_index_configured",
    "threads_with_live_pauses",
]
