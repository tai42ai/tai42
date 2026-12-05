"""Locating an arq job by id across this deployment's queues.

arq stores no queue on a queued job, and a ``Job`` handle reads only its own queue's
sorted set, so a handle on another queue reads a queued job as not found. Every
derived queue a task is sent to is recorded in the queue registry
(:attr:`~tai42_backend_arq.settings.ArqSettings.arq_queue_registry_key`), and a
handle built from a bare id is pinned to the queue holding that id. A handle asked
only whether a job is in progress needs no queue: arq reads the result and
in-progress keys before any queue score.

``redis`` is typed ``Any``: redis-py types each command's return as the union of its
sync and async shapes, while the asyncio client always returns an awaitable.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from arq.constants import job_key_prefix
from arq.jobs import Job, JobDef, deserialize_job

from tai42_backend_arq.settings import arq_settings, job_deserializer

logger = logging.getLogger(__name__)


async def register_queue(redis: Any, queue: str) -> None:
    """Record ``queue`` in the queue registry; the settings queue is implied and never stored."""
    settings = arq_settings()
    if queue != settings.queue_name:
        await redis.sadd(settings.arq_queue_registry_key, queue)


async def known_queues(redis: Any) -> list[str]:
    """The settings queue, then every registered derived queue in sorted order."""
    settings = arq_settings()
    registered = {member.decode() for member in await redis.smembers(settings.arq_queue_registry_key)}
    return [settings.queue_name, *sorted(registered - {settings.queue_name})]


async def holding_queue(redis: Any, job_id: str) -> str:
    """The known queue holding ``job_id``, or the settings queue for an id on none.

    An id on no known queue is finished, has a result only, or was never sent. An id on
    more than one queue raises ``RuntimeError``.
    """
    queues = await known_queues(redis)
    async with redis.pipeline(transaction=False) as pipe:
        for queue in queues:
            pipe.zscore(queue, job_id)
        scores = await pipe.execute()
    hits = [queue for queue, score in zip(queues, scores, strict=True) if score is not None]
    if len(hits) > 1:
        raise RuntimeError(f"job {job_id} is queued on more than one queue: {hits}")
    return hits[0] if hits else queues[0]


async def queue_entries(redis: Any, queue: str) -> list[JobDef]:
    """Each job waiting on ``queue``, with its zset score and id set.

    arq runs a job only while its definition key exists, so an entry whose definition is
    gone is no waiting job and is left out. A worker finishing a job deletes its definition
    and its queue entry together, so an entry no longer queued has left the queue and needs
    no warning; one still queued never runs and is left out with a warning.
    """
    entries = await redis.zrange(queue, 0, -1, withscores=True)
    raws = await asyncio.gather(*(redis.get(job_key_prefix + member.decode()) for member, _ in entries))
    jobs: list[JobDef] = []
    for (member, score), raw in zip(entries, raws, strict=True):
        job_id = member.decode()
        if raw is None:
            if await redis.zscore(queue, job_id) is not None:
                logger.warning(
                    "queue %s: entry %s has no job definition; arq fails it at the next pick-up", queue, job_id
                )
            continue
        job = deserialize_job(raw, deserializer=job_deserializer)
        job.score = int(score)
        job.job_id = job_id
        jobs.append(job)
    return jobs


async def job_handle(redis: Any, job_id: str, queue: str | None = None) -> Job:
    """A ``Job`` handle for ``job_id`` pinned to ``queue``, by default the :func:`holding_queue`.

    On the settings queue an id on no known queue is answered from arq's per-id result and
    in-progress keys alone.
    """
    if queue is None:
        queue = await holding_queue(redis, job_id)
    return Job(job_id, redis, _queue_name=queue, _deserializer=job_deserializer)


def in_progress_handle(redis: Any, job_id: str) -> Job:
    """A ``Job`` handle for asking whether ``job_id`` is in progress, built with no queue lookup.

    The handle names the settings queue, which can read a job queued on another queue as
    ``not_found`` but never changes whether the status is ``in_progress``.
    """
    return Job(job_id, redis, _queue_name=arq_settings().queue_name, _deserializer=job_deserializer)
