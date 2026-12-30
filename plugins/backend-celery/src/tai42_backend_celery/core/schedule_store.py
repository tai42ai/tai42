"""The Celery schedule store: each schedule a RedBeat entry firing ``tool_execution``.

A schedule is RedBeat's entry hash ``redbeat:{name}`` (its ``definition`` field holds the
name, args, kwargs, cadence and RedBeat's ``enabled`` flag, the negation of ``paused``; its ``meta``
field the last run and a next run set by hand) plus its member in the schedule zset
``redbeat::schedule``, keyed by the entry key and scored with the next run's timestamp in whole
seconds. ``meta`` decides when Beat fires the entry (:mod:`~tai42_backend_celery.core.entry_firing`)
and the score when Beat loads it, so the two are always written together. Each write of a schedule's
runs is one transaction, which Beat's own claim of a fire meets whole or not at all. Every entry is
a zset member, paused or not: Beat passes over a paused entry's runs and moves its next run on.
The hash's ``fire_error`` field holds the words of the entry's failed fire, or of its removed target, a
``ScheduleRowError`` dump, and its ``ownership`` field the schedule's ownership fields, a
``ScheduleOwnership`` dump.
The zset also holds the backend's held jobs (:mod:`~tai42_backend_celery.core.held_jobs`) and the
entries the beat keeps for itself, Celery's cleanup of old results and the app's
``beat_schedule``. They are no schedules here: a held job's name starts with ``:``, the cleanup fires a
task of its own, and RedBeat keeps the names of the others in its set of statics.
Every read and write goes through the host's pooled Redis client. A name starting with ``:`` would
take one of RedBeat's own keys beside the entries (its schedule zset, its lock, its statics) or a held
job's, so no schedule has one.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from celery.schedules import ParseException
from redbeat.decoder import RedBeatJSONEncoder
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleOwnership,
    ScheduleRecord,
    ScheduleRowError,
    StoredSchedule,
)
from tai42_kit.backend import error_written_since_read, fired_kwargs, read_stored_ownership, rekeyed_kwargs
from tai42_kit.clients.impl.redis import RedisClient

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.entry_firing import ScheduledEntry, cadence_from_now, queue_run_state
from tai42_backend_celery.core.redbeat_mapping import from_redbeat, to_celery_schedule, to_redbeat
from tai42_backend_celery.core.settings import CelerySettings, celery_settings
from tai42_backend_celery.core.shown_arguments import shown_arguments
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK, tool_execution

#: The entry-hash field holding the words of the entry's failed fire, or of its removed target.
_FIRE_ERROR_FIELD = "fire_error"

#: The hash field holding the schedule's ownership fields.
_OWNERSHIP_FIELD = "ownership"

#: The entry the beat stores by itself where the result backend expires no result.
_CLEANUP_ENTRY = "celery.backend_cleanup"

#: What the name of a key that is no schedule's starts with, after the key prefix: RedBeat's own, a held job's.
_REDBEAT_OWN = ":"


def _redbeat_redis() -> AbstractAsyncContextManager[Any]:
    """The pooled async Redis client for the RedBeat store, typed ``Any``.

    It connects with the full ``CELERY_REDBEAT_*`` connection settings, read as bytes
    (:func:`_text` decodes). redis-py annotates each command as a sync/async union that
    cannot be awaited as-is.
    """
    return tai42_app.clients.client_ctx(
        RedisClient, **{**celery_settings().redbeat.client_kwargs(), "decode_responses": False}
    )


def _text(value: Any) -> Any:
    """Decode Redis bytes to text (the pooled client may return either)."""
    return value.decode() if isinstance(value, bytes | bytearray) else value


def _read_fire_error(stored: bytes | str | None) -> ScheduleRowError | None:
    """The error an entry hash's ``fire_error`` field holds, ``None`` where the field is absent."""
    return None if stored is None else ScheduleRowError.model_validate_json(stored)


async def _read_entry(
    r: Any, settings: CelerySettings, key: str
) -> tuple[dict[str, Any], float | None, ScheduleRowError | None, ScheduleOwnership] | None:
    """The entry's parsed ``definition``, its zset score, its fire error and its ownership, read at one server instant.

    One MULTI/EXEC pipeline reads them, so a concurrent delete and re-create cannot show a
    state the store never passed through. ``None`` when the entry and its member are both
    gone, for a name starting with ``:``, and for an entry the beat keeps for itself; a member with no
    ``definition`` beside it raises ``KeyError``.
    """
    name = key.removeprefix(settings.redbeat_key_prefix)
    if name.startswith(_REDBEAT_OWN):
        return None
    async with r.pipeline(transaction=True) as pipe:
        pipe.hget(key, "definition")
        pipe.zscore(settings.redbeat_schedule_key, key)
        pipe.hget(key, _FIRE_ERROR_FIELD)
        pipe.hget(key, _OWNERSHIP_FIELD)
        pipe.sismember(settings.redbeat_statics_key, name)
        definition, score, fire_error, ownership, static = await pipe.execute()
    if not definition:
        if score is None:
            return None
        raise KeyError(f"schedule zset lists {key!r} but hash {key!r} has no 'definition'")
    parsed = json.loads(_text(definition))
    if static or parsed["task"] != TOOL_EXECUTION_TASK:
        return None
    return (
        parsed,
        None if score is None else float(score),
        _read_fire_error(fire_error),
        read_stored_ownership(name, ownership, key),
    )


def _sent_job(args: list[Any], kwargs: dict[str, Any], options: dict[str, Any]) -> str:
    """Send a ``tool_execution`` job with the send ``options`` and answer its id alone.

    Celery keeps a result backend per thread, and a freed result object unsubscribes over the one it was made with,
    so the object is freed on the sending thread.
    """
    return tool_execution.apply_async(args=args, kwargs=kwargs, **options).id


def _stored(
    settings: CelerySettings,
    key: str,
    definition: dict[str, Any],
    score: float | None,
    error: ScheduleRowError | None,
    ownership: ScheduleOwnership,
) -> StoredSchedule:
    return StoredSchedule(
        name=key.removeprefix(settings.redbeat_key_prefix),
        args=list(definition.get("args") or []),
        kwargs=dict(definition.get("kwargs") or {}),
        cadence=from_redbeat(definition["schedule"]),
        paused=_paused(key, definition),
        ownership=ownership,
        next_run_at_ts=score,
        error=error,
    )


def _paused(key: str, definition: dict[str, Any]) -> bool:
    """The negation of the definition's ``enabled`` flag; a definition without a boolean one raises ``ValueError``."""
    enabled = definition.get("enabled")
    if enabled is True or enabled is False:
        return not enabled
    raise ValueError(f"RedBeat entry {key!r} carries no boolean 'enabled' flag in its definition, got {enabled!r}")


def _queue_fire_error(pipe: Any, key: str, error: ScheduleRowError | None) -> None:
    """Queue the write of the entry hash's ``fire_error``, or the field's removal."""
    if error is None:
        pipe.hdel(key, _FIRE_ERROR_FIELD)
    else:
        pipe.hset(key, _FIRE_ERROR_FIELD, error.model_dump_json())


class CeleryScheduleStore:
    """The RedBeat store of Celery's schedules."""

    def check_name(self, name: str) -> None:
        """Raise ``ValueError`` for a name whose entry key could be a key RedBeat or an entry the beat keeps for itself.

        The beat stores its own entries at each start, over a schedule of the same name.
        """
        if name.startswith(_REDBEAT_OWN):
            raise ValueError("a name starting with ':' is one of RedBeat's own keys")
        if name == _CLEANUP_ENTRY or name in celery_app.conf.beat_schedule:
            raise ValueError("the beat keeps an entry of its own under this name")

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        """Raise ``ValueError`` for a cadence Beat cannot fire: one Celery cannot build or with no next run.

        Celery raises ``ParseException`` for a field it cannot parse and ``RuntimeError`` for a crontab
        matching no time; both are raised again as ``ValueError``.
        """
        try:
            to_celery_schedule(cadence).remaining_estimate(datetime.now(UTC))
        except (ParseException, RuntimeError) as exc:
            raise ValueError(str(exc)) from exc

    @property
    def holds_paused(self) -> bool:
        """``True``: a paused entry keeps its hash and its zset member, its ``enabled`` flag off."""
        return True

    async def write(self, record: ScheduleRecord) -> None:
        """Store ``record`` as the RedBeat entry of its name in one transaction, its next run the cadence's from now.

        The definition holds the fields RedBeat's own save writes. The last run and the set next run of a
        replaced schedule are dropped. The name leaves RedBeat's set of statics: one a former
        ``beat_schedule`` entry left there would hide the schedule, and the beat's next start would delete it.
        """
        settings = celery_settings()
        key = settings.redbeat_task_key(record.name)
        kwargs = fired_kwargs(record, settings.tool_name_arg)
        definition = {
            "name": record.name,
            "task": TOOL_EXECUTION_TASK,
            "args": record.args,
            "kwargs": kwargs,
            "options": await shown_arguments(kwargs),
            "schedule": to_redbeat(record.cadence),
            "enabled": not record.paused,
        }
        meta, score = cadence_from_now(celery_app, to_celery_schedule(record.cadence), {})
        async with _redbeat_redis() as r, r.pipeline(transaction=True) as pipe:
            pipe.hset(key, _OWNERSHIP_FIELD, record.ownership.model_dump_json())
            pipe.hset(key, "definition", json.dumps(definition, cls=RedBeatJSONEncoder))
            queue_run_state(pipe, settings.redbeat_schedule_key, key, meta, score)
            pipe.srem(settings.redbeat_statics_key, record.name)
            await pipe.execute()

    async def exists(self, name: str) -> bool:
        """Whether :meth:`read` finds the schedule ``name``."""
        return await self.read(name) is not None

    async def read(self, name: str) -> StoredSchedule | None:
        """The entry of ``name``, its next run the zset score; ``None`` for none stored or a name with ``:`` first."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            entry = await _read_entry(r, settings, key)
        return None if entry is None else _stored(settings, key, *entry)

    async def read_all(self) -> list[StoredSchedule]:
        """Every schedule's entry, paused or not: each is a member of the schedule zset."""
        settings = celery_settings()
        async with _redbeat_redis() as r:
            keys = [_text(member) for member in await r.zrange(settings.redbeat_schedule_key, 0, -1)]
            stored: list[StoredSchedule] = []
            for key in keys:
                entry = await _read_entry(r, settings, key)
                if entry is not None:
                    stored.append(_stored(settings, key, *entry))
        return stored

    async def delete(self, name: str) -> bool:
        """Remove the entry hash and its zset member in one transaction, so Beat never finds one without the other."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r, r.pipeline(transaction=True) as pipe:
            pipe.hexists(key, "definition")
            pipe.zrem(settings.redbeat_schedule_key, key)
            pipe.delete(key)
            stored, _, _ = await pipe.execute()
        return bool(stored)

    async def _edited(self, name: str, edit: Callable[[Any, str, str, str | None], Awaitable[None]]) -> bool:
        """Change the entry of ``name`` in one transaction on the entry as it stands; ``False`` when none is stored.

        ``edit`` is handed the transaction to queue its writes on and the stored ``definition``, ``meta`` and
        ``fire_error``. The transaction watches the entry's hash and is decided again when the hash changed under
        it, so an entry deleted meanwhile stays deleted.
        """
        key = celery_settings().redbeat_task_key(name)

        async def change(pipe: Any) -> bool:
            definition, meta, fire_error = await pipe.hmget(key, "definition", "meta", _FIRE_ERROR_FIELD)
            if not definition:
                return False
            pipe.multi()
            await edit(pipe, _text(definition), _text(meta), _text(fire_error))
            return True

        async with _redbeat_redis() as r:
            return await r.transaction(change, key, value_from_callable=True)

    async def set_paused(self, name: str, paused: bool) -> bool:
        """Set the definition's flag; a resumed entry whose next run came while it was paused is moved on with it.

        Such an entry takes the cadence's next time from now, in the transaction that sets the flag, and a
        set next run that has passed is dropped. Every other entry keeps its next run.
        """
        settings = celery_settings()
        key = settings.redbeat_task_key(name)

        async def edit(pipe: Any, definition: str, meta: str, _fire_error: str | None) -> None:
            entry = ScheduledEntry.from_stored(celery_app, definition, meta)
            pipe.hset(key, "definition", json.dumps({**json.loads(definition), "enabled": not paused}))
            if not paused and not entry.enabled and entry.is_due()[0]:
                moved, score = cadence_from_now(celery_app, entry.schedule, {"total_run_count": entry.total_run_count})
                queue_run_state(pipe, settings.redbeat_schedule_key, key, moved, score)

        return await self._edited(name, edit)

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        """Write the entry hash's ``ownership`` and the ``runs_as`` pair in its definition's kwargs and their text."""
        key = celery_settings().redbeat_task_key(name)

        async def edit(pipe: Any, definition: str, _meta: str, _fire_error: str | None) -> None:
            stored = json.loads(definition)
            kwargs = rekeyed_kwargs(stored["kwargs"], record)
            rekeyed = {**stored, "kwargs": kwargs, "options": await shown_arguments(kwargs)}
            pipe.hset(key, "definition", json.dumps(rekeyed))
            pipe.hset(key, _OWNERSHIP_FIELD, record.stored_ownership().model_dump_json())

        return await self._edited(name, edit)

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        """Write the entry hash's ``fire_error``, or remove the field."""
        key = celery_settings().redbeat_task_key(name)

        async def edit(pipe: Any, _definition: str, _meta: str, _fire_error: str | None) -> None:
            _queue_fire_error(pipe, key, error)

        return await self._edited(name, edit)

    async def set_fire_outcome(
        self, name: str, outcome: ScheduleRowError | None, *, read: ScheduleRowError | None
    ) -> bool:
        """Write ``outcome`` to the entry hash's ``fire_error`` unless an error was written there since ``read``."""
        key = celery_settings().redbeat_task_key(name)

        async def edit(pipe: Any, _definition: str, _meta: str, fire_error: str | None) -> None:
            if not error_written_since_read(_read_fire_error(fire_error), read):
                _queue_fire_error(pipe, key, outcome)

        return await self._edited(name, edit)

    async def run_now(self, name: str) -> bool:
        """Send the entry's job at once, as Beat sends it, paused or not; the entry and its next run are kept."""
        key = celery_settings().redbeat_task_key(name)
        async with _redbeat_redis() as r:
            definition = await r.hget(key, "definition")
        if not definition:
            return False
        parsed = json.loads(_text(definition))
        kwargs = parsed["kwargs"]
        await asyncio.to_thread(_sent_job, parsed["args"], kwargs, await shown_arguments(kwargs))
        return True

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Rewrite the cadence, the next run, or both, in one transaction.

        A given next run is written to the entry's ``meta``, where Beat reads it, and its whole second
        to the score. A new cadence alone starts from now, as :meth:`write` leaves a new entry: the
        last run is now, a next run set before is dropped, and the score is the cadence's next time.
        """
        settings = celery_settings()
        key = settings.redbeat_task_key(name)

        async def edit(pipe: Any, stored_definition: str, stored_meta: str, _fire_error: str | None) -> None:
            definition, meta = json.loads(stored_definition), json.loads(stored_meta)
            if cadence is not None:
                definition["schedule"] = to_redbeat(cadence)
            if next_run_at_ts is not None:
                meta, score = {**meta, "next_run_at": float(next_run_at_ts)}, math.floor(next_run_at_ts)
            else:
                assert cadence is not None  # noqa: S101 the contract gives at least one change
                meta, score = cadence_from_now(celery_app, to_celery_schedule(cadence), meta)
            pipe.hset(key, "definition", json.dumps(definition))
            queue_run_state(pipe, settings.redbeat_schedule_key, key, meta, score)

        return await self._edited(name, edit)
