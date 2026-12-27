"""The jobs the schedule store holds until their time: each a RedBeat entry of one run, sent by the beat.

A held job is the entry hash ``<prefix>:<task id>``, its task id starting with ``held-``, plus its
member in the schedule zset. The hash's ``definition`` has no schedule, so nothing follows its one run,
and its ``held_call`` field is the whole call (arguments, keyword arguments and send options, the task id
among them) as the app's task serializer writes a message, so the beat sends what the door would have
sent. The run state is every entry's (:func:`~tai42_backend_celery.core.entry_firing.queue_run_state`):
the due time is a set next run. The beat takes the member out as it claims the run and removes the hash
once the job is sent.

The names start with ``:``, which no schedule's does, so the store's schedules never meet a held job.
Only a job the broker would deliver again before its time is held (:func:`visibility_timeout`), and its
task id says so: the cancel of any other task, and the list of a broker that delivers none again, never
read the store. A store whose address nobody gave holds no job and is never read either: such a
deployment may run none. The calls block on Redis, over RedBeat's own client.
"""

from __future__ import annotations

import json
import math
from typing import Any

from kombu.transport.redis import Transport as RedisTransport
from kombu.utils.uuid import uuid
from redbeat.schedulers import get_redis

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.entry_firing import dump_held_call, queue_run_state
from tai42_backend_celery.core.settings import celery_settings
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK

#: What the task id of each held job starts with.
_HELD_ID = "held-"


def visibility_timeout() -> float | None:
    """The seconds after which the broker delivers an unacknowledged task again; ``None`` for one that does not.

    Read as kombu's Redis channel reads it: the transport option, else the channel's own default.
    """
    transport: Any = celery_app.connection_for_write().get_transport_cls()
    if not issubclass(transport, RedisTransport):
        return None
    return celery_app.conf.broker_transport_options.get("visibility_timeout", transport.Channel.visibility_timeout)


def _entry_name(task_id: str) -> str:
    return f":{task_id}"


def hold(due_ts: float, args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any]) -> str:
    """Store the ``tool_execution`` call, due at the POSIX timestamp ``due_ts``, and return its new task id.

    Raises ``ValueError`` when no address of the store was given.
    """
    settings = celery_settings()
    if not settings.redbeat.address_given:
        raise ValueError(
            "a job due no sooner than the Redis broker's visibility timeout is held in the schedule store, whose "
            "address is not set: set CELERY_REDBEAT_REDIS_URL (or TAI_DEFAULT_REDIS_URL) and run the beat"
        )
    task_id = f"{_HELD_ID}{uuid()}"
    name = _entry_name(task_id)
    key = settings.redbeat_task_key(name)
    definition = {
        "name": name,
        "task": TOOL_EXECUTION_TASK,
        "enabled": True,
        "held_call": dump_held_call(celery_app, args, kwargs, {**options, "task_id": task_id}),
    }
    with get_redis(celery_app).pipeline(transaction=True) as pipe:
        pipe.hset(key, "definition", json.dumps(definition))
        queue_run_state(
            pipe,
            settings.redbeat_schedule_key,
            key,
            {"last_run_at": None, "next_run_at": due_ts},
            math.floor(due_ts),
        )
        pipe.execute()
    return task_id


def unhold(task_id: str) -> bool:
    """Remove the held job; whether it was still waiting, so that the beat never sends it.

    ``False`` for a job the store does not hold and for one the beat has claimed: that one is being
    sent, and is not put back if its send fails.
    """
    settings = celery_settings()
    if not task_id.startswith(_HELD_ID) or not settings.redbeat.address_given:
        return False
    key = settings.redbeat_task_key(_entry_name(task_id))
    with get_redis(celery_app).pipeline(transaction=True) as pipe:
        pipe.zrem(settings.redbeat_schedule_key, key)
        pipe.delete(key)
        waiting, _ = pipe.execute()
    return bool(waiting)


def held() -> dict[str, float]:
    """Each waiting job's task id with the POSIX timestamp it is due at, in whole seconds, the next due first."""
    settings = celery_settings()
    if visibility_timeout() is None or not settings.redbeat.address_given:
        return {}
    own, held_id = settings.redbeat_task_key(_entry_name("")), settings.redbeat_task_key(_entry_name(_HELD_ID))
    members = get_redis(celery_app).zrange(settings.redbeat_schedule_key, 0, -1, withscores=True)
    return {key.removeprefix(own): score for key, score in members if key.startswith(held_id)}
