"""A stack's checkpoint store opened by the harness through the kit, as the stack opens it."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

from langchain_core.runnables import RunnableConfig
from tai42_contract.app import tai42_app
from tai42_skeleton.monitoring.noop import NoOpMonitoring


@contextlib.asynccontextmanager
async def opened_checkpoint_store(provider: str, conn_string: str) -> AsyncIterator[tuple[Any, Any, Any]]:
    """The ``provider`` store at ``conn_string`` as ``(saver, ledger, resource)``, under the harness's settings.

    The kit's saver reads the app's monitoring on every store call, so the store is open under an app whose
    monitoring records nothing."""
    from tai42_kit.llm.checkpoint.checkpoint import create_checkpoint_resource, get_saver_from_resource
    from tai42_kit.settings import reset_all_settings

    reset_all_settings()
    app = SimpleNamespace(monitoring=SimpleNamespace(active=NoOpMonitoring()))
    with tai42_app.bound(app):
        resource, close = await create_checkpoint_resource(provider, conn_string)
        try:
            yield get_saver_from_resource(provider, resource), resource.ledger, resource
        finally:
            await close()
            reset_all_settings()


def thread_config(thread_id: str) -> RunnableConfig:
    """The config that names the thread ``thread_id``'s latest checkpoint."""
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}


__all__ = ["opened_checkpoint_store", "thread_config"]
