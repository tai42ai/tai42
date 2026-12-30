"""A config reload re-imports this plugin's whole package between the worker runtime's build and its run.

The host re-imports the package named as its ``backend_module`` on every epoch build, the
first-connect resync before the worker's boot-ready latch included, so the package's import-time
registrations re-fire into each epoch. The test builds the runtime, re-imports the package the way
the host does (every module of it popped from ``sys.modules``, then imported again), and then runs
jobs enqueued by name through the built worker, over an in-process fake Redis server: they run the
job functions its build wrapped, never the re-imported copies.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import pytest
from arq.connections import ArqRedis
from tai42_kit.backend import stored_schedules
from tai42_kit.fork_gate import fork_gate
from tai42_kit.plugins.testing import package_reimport, registrations_kept

import tai42_backend_arq
from tai42_backend_arq import pool, worker
from tai42_backend_arq.worker import ArqWorkerRuntime

from .conftest import StubApp, built_worker

_FUNCTIONS = ("task_scheduler", "callback_job", "tool_execution")
_SPANNED = ("callback_job", "tool_execution")
_RUNS_WITHIN = 5.0

# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
pytestmark = pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")


@pytest.fixture
def reimport_package(stub_app: StubApp) -> Iterator[Callable[[], ModuleType]]:
    """Re-import the plugin's package as the host's reload does; the test process gets its own copies back after.

    The re-import registers into the stub app, as it does into the host's; after it the stub app's
    facets hold the registrations they held before, and ``sys.modules`` the modules it held before.
    """
    with (
        registrations_kept(stub_app),
        stored_schedules.registrations_kept(),
        package_reimport(tai42_backend_arq) as reimport,
    ):
        yield reimport


@pytest.fixture
def job_bodies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[int]]:
    """Each job function the build wraps replaced by one that records the job spans it ran inside, keyed by name."""
    seen: dict[str, list[int]] = {name: [] for name in _FUNCTIONS}

    def recorder(name: str) -> Any:
        async def body(ctx: dict[str, Any], *args: Any, **kwargs: Any) -> str:
            seen[name].append(fork_gate.live_spans)
            return name

        body.__qualname__ = name
        return body

    for name in _FUNCTIONS:
        monkeypatch.setattr(worker, name, recorder(name))
    return seen


async def test_after_a_reimport_the_worker_runs_its_jobs_through_the_functions_its_build_wrapped(
    reimport_package: Callable[[], ModuleType], job_bodies: dict[str, list[int]], queue: ArqRedis
) -> None:
    runtime = ArqWorkerRuntime.from_args(["--burst"])
    runtime.bind_progress(lambda *, next_within: None)
    await runtime.build()
    try:
        built = {name: runtime.worker.functions[name].coroutine for name in _FUNCTIONS}

        reimport_package()
        assert sys.modules[worker.__name__] is not worker

        assert {name: runtime.worker.functions[name].coroutine for name in _FUNCTIONS} == built
        for name in _SPANNED:
            assert await queue.enqueue_job(name) is not None
        await asyncio.wait_for(runtime.run_on_loop(), _RUNS_WITHIN)
    finally:
        await runtime.aclose()

    # Each job ran the body the build wrapped, inside the fork gate's job span the wrap holds.
    assert job_bodies == {"task_scheduler": [], "callback_job": [1], "tool_execution": [1]}


async def test_after_a_reimport_the_worker_s_connections_keep_the_address_it_was_given(
    reimport_package: Callable[[], ModuleType], redis_url: str
) -> None:
    given = redis_url.removesuffix("/0") + "/3"
    async with built_worker("--redis-url", given):
        reimport_package()

        assert sys.modules[pool.__name__] is not pool
        assert sys.modules[pool.__name__].enqueue_client_kwargs()["url"] == given
