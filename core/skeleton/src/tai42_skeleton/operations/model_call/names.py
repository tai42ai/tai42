"""The names a model call's thread is stored, driven and paused under, and the names of its run kind and hidden tools.

The stored name is ``model-call:<principal>:<thread>``, the principal percent-encoded (every character but letters,
digits and ``-._~``) so the first ``:`` after it ends it and no two pairs of principal and thread make one name. A
thread is one on its checkpoint provider: its drive lease and its pauses are keyed by the provider and the stored name.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import quote
from uuid import uuid4

#: The model call's tool face.
MODEL_CALL_TOOL: Final = "model_call"

#: The run kind a model call declares.
MODEL_CALL_RUN_KIND: Final = "model-call"

#: The hidden tool an answer to a paused model call's question fires.
MODEL_CALL_RESUME_TOOL: Final = "model_call_resume"

#: The hidden tool a run nested in a model call fires with its end, under the chain key the call bound.
MODEL_CALL_CHAIN_DELIVERY_TOOL: Final = "model_call_deliver_chained"

#: The prefix that keeps a model call's threads apart from every other owner's in one store.
THREAD_PREFIX: Final = "model-call"


def stored_thread_name(principal: str, thread: str) -> str:
    """The stored name of ``principal``'s thread ``thread``."""
    return f"{THREAD_PREFIX}:{quote(principal, safe='-._~')}:{thread}"


def minted_thread_name(principal: str) -> str:
    """A stored name minted for one run of ``principal``'s, named to no caller."""
    return stored_thread_name(principal, f"run-{uuid4().hex}")


def thread_key(provider: str, stored_name: str) -> str:
    """The key of the thread ``stored_name`` on the checkpoint provider ``provider``: ``<provider>:<stored name>``.

    A provider name holds no ``:``, so the first ``:`` ends it.
    """
    return f"{provider}:{stored_name}"


def split_thread_key(key: str) -> tuple[str, str]:
    """The provider and the stored name of a thread's key."""
    provider, _, stored_name = key.partition(":")
    return provider, stored_name


__all__ = [
    "MODEL_CALL_CHAIN_DELIVERY_TOOL",
    "MODEL_CALL_RESUME_TOOL",
    "MODEL_CALL_RUN_KIND",
    "THREAD_PREFIX",
    "minted_thread_name",
    "split_thread_key",
    "stored_thread_name",
    "thread_key",
]
