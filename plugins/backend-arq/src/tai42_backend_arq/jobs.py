"""Locating an arq job by id across this deployment's queues.

arq stores no queue on a queued job, and a ``Job`` handle reads only its own queue's
sorted set, so a handle on another queue reads a queued job as not found. Every
derived queue a task is sent to is recorded in the queue registry
(:attr:`~tai42_backend_arq.settings.ArqSettings.arq_queue_registry_key`), and a
handle built from a bare id is pinned to the queue holding that id.

arq's job, in-progress and result keys carry no queue, so on a Redis several deployments
share they hold every deployment's jobs. arq keeps a job on its queue until it ends, and
names the queue in the result it keeps, which tell this deployment's jobs from the others'.

``redis`` is typed ``Any``: redis-py types each command's return as the union of its
sync and async shapes, while the asyncio client always returns an awaitable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from operator import attrgetter
from typing import Any

from arq.constants import in_progress_key_prefix, job_key_prefix, result_key_prefix
from arq.jobs import Job, JobDef, JobResult, deserialize_job, deserialize_result

from tai42_backend_arq.settings import arq_settings, job_deserializer

logger = logging.getLogger(__name__)


def assert_queued(job: Job | None, what: str) -> Job:
    """``job``, arq's answer to the enqueue of ``what``; the ``None`` of one it did not confirm raises ``RuntimeError``.

    arq answers a connection lost during its write as it answers an id already taken.
    """
    if job is None:
        raise RuntimeError(f"arq did not confirm that {what} was queued")
    return job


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


async def holding_queue(redis: Any, job_id: str) -> str | None:
    """The known queue holding ``job_id``, or ``None`` for an id on none.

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
    return hits[0] if hits else None


@dataclass(frozen=True)
class QueueEntry:
    """A job on a queue: its id, its zset score (the ms it is due at) and whether a worker is running it.

    ``function`` is ``None`` for a running job whose definition expired meanwhile.
    """

    job_id: str
    score: int
    function: str | None
    running: bool


async def queue_entries(redis: Any, queue: str) -> list[QueueEntry]:
    """Each job on ``queue``, waiting or running, their definitions and in-progress keys read in one command.

    arq starts a job only while its definition key exists, so an entry whose definition is
    gone and which no worker runs is no waiting job and is left out. A worker finishing a job
    deletes its definition and its queue entry together, so an entry no longer queued has left
    the queue and needs no warning; one still queued never runs and is left out with a warning.
    """
    members = await redis.zrange(queue, 0, -1, withscores=True)
    if not members:
        return []
    job_ids = [member.decode() for member, _ in members]
    values = await redis.mget(
        [job_key_prefix + job_id for job_id in job_ids] + [in_progress_key_prefix + job_id for job_id in job_ids]
    )
    definitions, claims = values[: len(job_ids)], values[len(job_ids) :]
    entries: list[QueueEntry] = []
    for job_id, (_, score), raw, claim in zip(job_ids, members, definitions, claims, strict=True):
        running = claim is not None
        if raw is None and not running:
            if await redis.zscore(queue, job_id) is not None:
                logger.warning(
                    "queue %s: entry %s has no job definition; arq fails it at the next pick-up", queue, job_id
                )
            continue
        function = None if raw is None else deserialize_job(raw, deserializer=job_deserializer).function
        entries.append(QueueEntry(job_id=job_id, score=int(score), function=function, running=running))
    return entries


async def kept_results(redis: Any) -> list[JobResult]:
    """Every job result arq still keeps, any deployment's, in the order the jobs were sent, read in one command."""
    keys = await redis.keys(result_key_prefix + "*")
    if not keys:
        return []
    results: list[JobResult] = []
    for key, raw in zip(keys, await redis.mget(keys), strict=True):
        # A result whose keep time ended since the keys were read.
        if raw is None:
            continue
        result = deserialize_result(raw, deserializer=job_deserializer)
        result.job_id = key.decode().removeprefix(result_key_prefix)
        results.append(result)
    return sorted(results, key=attrgetter("enqueue_time"))


async def job_info(redis: Any, job_id: str) -> JobDef | JobResult | None:
    """The result arq keeps of ``job_id``, else its definition, else ``None``, whichever deployment's it is."""
    return await Job(job_id, redis, _deserializer=job_deserializer).info()


async def job_handle(redis: Any, job_id: str, queue: str | None = None) -> Job:
    """A ``Job`` handle for ``job_id`` pinned to ``queue``, by default the :func:`holding_queue`.

    On the settings queue an id on no known queue is answered from arq's per-id result and
    in-progress keys alone.
    """
    if queue is None:
        queue = await holding_queue(redis, job_id) or arq_settings().queue_name
    return Job(job_id, redis, _queue_name=queue, _deserializer=job_deserializer)
