"""The end of an RQ job: the statuses read as its end, and the wait that reads it.

The wait reads the job hash's ``status`` and the result stream RQ keeps in Redis, over the pooled
async client (:func:`async_redis`).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import pickle
import time
import zlib
from contextlib import AbstractAsyncContextManager
from typing import Any, NamedTuple

from rq.job import JobStatus
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_backend_rq.settings import RqSettings, rq_client_kwargs, rq_settings

#: The statuses of a job that has ended: it runs no further and nothing is left to cancel or stop.
#: ``FINISHED`` carries the job's result and ``FAILED`` its stored failure; ``STOPPED`` and
#: ``CANCELED`` end it without either.
ENDED_STATUSES = frozenset({JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED})

#: How often a wait re-reads the job's status.
_POLL_SECONDS = 0.25


class JobEnd(NamedTuple):
    """What a wait read of a job: whether it ended, its status word, and what it ended with.

    ``value`` is a finished job's result, or the text of a job that ended without one (stopped,
    cancelled, no longer held by RQ, whose status reads ``unknown``, or finished with its result no
    longer held, ``result_lost``); ``None`` while not ready.
    """

    ready: bool
    status: str
    value: Any
    result_lost: bool = False

    @property
    def has_result(self) -> bool:
        """Whether the job finished and its result is still held."""
        return self.status == JobStatus.FINISHED and not self.result_lost


def async_redis() -> AbstractAsyncContextManager[Any]:
    """The pooled async Redis client, typed ``Any``.

    redis-py shares one command stub between its sync and async clients, so the erasure keeps every
    ``await r...`` call sound.
    """
    return client_ctx(RedisClient, **rq_client_kwargs())


def redis_text(value: bytes | str) -> str:
    """A Redis reply as text."""
    return value.decode() if isinstance(value, bytes) else value


def ended_result(end: JobEnd) -> Any:
    """The result of a job that ended; ``RuntimeError`` with the end's text when it ended without one."""
    if not end.has_result:
        raise RuntimeError(end.value)
    return end.value


async def _read_failure_reason(r: Any, settings: RqSettings, task_id: str) -> str:
    """The failed job's stored traceback text (its newest result).

    RQ persists a failed job's exception only as the compressed ``exc_string`` of the result
    stream; when absent, no details are retained.
    """
    entries = await r.xrevrange(settings.rq_result_key(task_id), count=1)
    if entries:
        raw = entries[0][1].get(b"exc_string")
        if raw:
            return zlib.decompress(base64.b64decode(raw)).decode()
    return "no failure details retained"


async def _read_finished(r: Any, settings: RqSettings, task_id: str, status: str) -> JobEnd:
    """A finished job's end: its stored result, the newest entry of its result stream.

    A recurring job reuses its id, so only the latest entry is the result. A stream with no entry
    left is the result no longer held.
    """
    stream_key = settings.rq_result_key(task_id)
    stream_entries = await r.xrevrange(stream_key, count=1)
    if not stream_entries:
        return JobEnd(True, status, f"No result found for task {task_id} in stream {stream_key}", result_lost=True)
    result_bytes = stream_entries[0][1].get(b"return_value")
    if not result_bytes:
        return JobEnd(True, status, None)
    try:
        value = pickle.loads(base64.b64decode(result_bytes))  # noqa: S301 deserializes this worker's own result payload, not external input
    except (binascii.Error, pickle.UnpicklingError) as e:
        raise ValueError(f"Failed to decode result for task {task_id}: {e}") from e
    return JobEnd(True, status, value)


async def wait_job_end(task_id: str, timeout: float | None) -> JobEnd:
    """Re-read the job's status until it ends or ``timeout`` seconds elapse; ``None`` reads it once.

    A failed job raises ``RuntimeError`` carrying its stored traceback text.
    """
    settings = rq_settings()
    deadline = None if timeout is None else time.monotonic() + timeout
    async with async_redis() as r:
        while True:
            status_raw = await r.hget(settings.rq_job_key(task_id), "status")
            if status_raw is None:
                return JobEnd(True, "unknown", f"Task {task_id} not found")
            status = redis_text(status_raw)
            if status == JobStatus.FINISHED:
                return await _read_finished(r, settings, task_id, status)
            if status == JobStatus.FAILED:
                raise RuntimeError(f"Task {task_id} failed: {await _read_failure_reason(r, settings, task_id)}")
            if status in ENDED_STATUSES:
                return JobEnd(True, status, f"Task {task_id} did not complete (status: {status})")
            if deadline is None or time.monotonic() >= deadline:
                return JobEnd(False, status, None)
            await asyncio.sleep(_POLL_SECONDS)
