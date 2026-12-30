"""What a job run by a real worker leaves to read back: its result as it was, or its own failure."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_backend_arq.settings import TaskFailedError

from .conftest import backend_tools, built_worker, submit_job

# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
pytestmark = pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")


@pytest.fixture
def read_back(queue: Any, bind_pool: Callable[[Any], None]) -> Callable[[], Awaitable[Any]]:
    """Queue one tool job, let a worker run it, and read its result as a caller does."""

    async def run() -> Any:
        bind_pool(queue)
        job = await submit_job()
        async with built_worker("--burst") as runtime:
            await asyncio.wait_for(runtime.run_on_loop(), 5)
        return await backend_tools().backend_task_result(job.job_id)

    return run


@pytest.mark.parametrize("number", [2**70, -(2**63) - 1])
async def test_a_whole_number_past_64_bits_reads_back_exactly(stub_app, read_back, number: int) -> None:
    stub_app.tools.reply.return_value = {"number": number}

    result = await read_back()

    assert result == {"number": number}
    assert type(result["number"]) is int


@dataclass
class QuotaError(Exception):
    """A failure that is a dataclass too."""

    limit: int


async def test_a_dataclass_failure_reads_back_as_the_tools_own_error(stub_app, read_back) -> None:
    stub_app.tools.reply.side_effect = QuotaError(limit=3)

    with pytest.raises(TaskFailedError) as failed:
        await read_back()

    assert failed.value.error_type == "QuotaError"
    assert failed.value.error_repr == "QuotaError(limit=3)"
    assert "Traceback (most recent call last):" in (failed.value.traceback_text or "")
