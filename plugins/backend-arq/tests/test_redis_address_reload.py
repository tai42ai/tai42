"""A changed ``ARQ_REDIS_URL`` moves the enqueue side alone: a running worker's pool is built at boot.

A worker left on the address it booted with never consumes a job sent to the new one, so the
address is ``recycle`` class and a change respawns the worker.
"""

from __future__ import annotations

import pytest
from tai42_kit.settings import registered_settings, reset_all_settings

from tai42_backend_arq.pool import enqueue_client_kwargs
from tai42_backend_arq.worker import ArqWorkerRuntime


# arq's ``Worker.close`` releases the pool through redis-py's deprecated ``close`` alias.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
async def test_a_changed_address_reaches_a_running_worker_by_a_respawn_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("ARQ_REDIS_URL", "redis://booted:6391/4")
        reset_all_settings()
        runtime = ArqWorkerRuntime.from_args([])
        await runtime.build()
        env.setenv("ARQ_REDIS_URL", "redis://changed:6392/5")
        reset_all_settings()

        assert enqueue_client_kwargs()["url"] == "redis://changed:6392/5"
        assert runtime.worker.pool.connection_pool.connection_kwargs["host"] == "booted"
    reset_all_settings()

    [group] = [info for info in registered_settings() if info.name == "ArqRedisSettings"]
    assert {field.name: field.reload_class for field in group.fields}["redis_url"] == "recycle"
