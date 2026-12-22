"""``tai42_app.compute`` reached by a tool of the served app: the job runs in a worker, the loop keeps serving.

A neutral consumer: a test-local tool hands a module-level job to ``tai42_app.compute.run``. While
a job that holds its interpreter lock runs, the serving loop delivers its heartbeat and answers
``GET /health``; the job's exception and the timeout reach the tool's caller.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from tai42_kit.process_testing import loop_serves_while_a_descendant_computes, until_a_descendant_computes
from tai42_kit.time_testing import poll_until

from tai42_skeleton.app.instance import app

from ._served_app import REQUEST_TIMEOUT_S, served

pytestmark = pytest.mark.usefixtures("door_context")

COMPUTE_MANIFEST = {
    "default_routers": "none",
    "routers_modules": ["tai42_skeleton.routers.health"],
    "tools": [{"title": "compute", "module": "tests.app._fixtures.compute_tools", "include": ["compute_probe"]}],
}
# A subject the backtracking job never ends on in a test's life.
ENDLESS_LENGTH = 64


async def _probe(job: str, arg: int, timeout: float | None = None) -> object:
    return await app.tools.run_tool("compute_probe", {"job": job, "arg": arg, "timeout": timeout})


@pytest.mark.usefixtures("as_the_platform")
async def test_a_gil_holding_job_leaves_the_serving_loop_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    async with served(monkeypatch, COMPUTE_MANIFEST):
        await _probe("backtrack", 10)  # the worker has imported the job's module
        job = asyncio.ensure_future(_probe("backtrack", ENDLESS_LENGTH))
        try:
            assert await loop_serves_while_a_descendant_computes(job)
        finally:
            job.cancel()
            await poll_until(job.done)


@pytest.mark.usefixtures("as_the_platform")
async def test_health_answers_while_a_compute_job_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    async with (
        served(monkeypatch, COMPUTE_MANIFEST) as server,
        httpx.AsyncClient(base_url=server.base_url, timeout=REQUEST_TIMEOUT_S) as client,
    ):
        await _probe("backtrack", 10)
        assert (await client.get("/health")).status_code == 200  # the connection is open

        job = asyncio.ensure_future(_probe("backtrack", ENDLESS_LENGTH))
        try:
            await until_a_descendant_computes(job)
            response = await client.get("/health")
            still_running = not job.done()
        finally:
            job.cancel()
            await poll_until(job.done)

    assert response.status_code == 200
    assert response.text == "OK"
    assert still_running, "the health check waited for the compute job"


@pytest.mark.usefixtures("as_the_platform")
async def test_the_jobs_exception_reaches_the_tools_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    async with served(monkeypatch, COMPUTE_MANIFEST):
        with pytest.raises(ValueError, match="the job refused input 0"):
            await app.tools.run_tool("compute_probe", {"job": "refuse", "arg": 0})


@pytest.mark.usefixtures("as_the_platform")
async def test_a_timeout_terminates_the_job_and_the_next_job_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    async with served(monkeypatch, COMPUTE_MANIFEST):
        with pytest.raises(TimeoutError, match="its worker was terminated"):
            await _probe("linger", 30, timeout=0.3)

        assert await _probe("backtrack", 10) is False
