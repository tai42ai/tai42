"""A changed ``RQ_REDIS_URL`` moves the enqueue side alone: a running worker's connection is built at boot.

A worker left on the address it booted with never consumes a job sent to the new one, so the
address is ``recycle`` class and a change respawns the worker.
"""

from __future__ import annotations

import pytest
from tai42_kit.settings import registered_settings, reset_all_settings

from tai42_backend_rq.settings import rq_client_kwargs
from tai42_backend_rq.worker import rq_redis_connection


def test_a_changed_address_reaches_a_running_worker_by_a_respawn_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("RQ_REDIS_URL", "redis://booted:6391/4")
        reset_all_settings()
        worker_connection = rq_redis_connection(None)
        env.setenv("RQ_REDIS_URL", "redis://changed:6392/5")
        reset_all_settings()

        assert rq_client_kwargs()["url"] == "redis://changed:6392/5"
        assert worker_connection.connection_pool.connection_kwargs["host"] == "booted"
    reset_all_settings()

    [group] = [info for info in registered_settings() if info.name == "RqRedisSettings"]
    assert {field.name: field.reload_class for field in group.fields}["redis_url"] == "recycle"
