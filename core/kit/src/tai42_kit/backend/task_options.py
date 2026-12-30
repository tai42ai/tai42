"""The options a dispatching branch tool takes beyond the tool's own arguments, and their split.

:data:`BACKEND_TASK_OPTS` are the task options every backend honours; a backend adds its own
through :attr:`~tai42_contract.backend.dispatch.TaskDoor.task_opts`. :data:`SCHEDULE_OPTS` are the
schedule branch's own arguments. Each becomes a keyword argument of the branch tool, so a
dispatch's kwargs carry them beside the tool's arguments until :func:`split_task_options` takes
them out; :func:`read_task_timing` then reads the timing options into the typed values every
door receives.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from tai42_contract.backend.scheduling import SCHEDULE_CADENCE_KEY, SCHEDULE_NAME_KEY

from tai42_kit.backend.callback import CallbackSchema, carry_forwarded_fire
from tai42_kit.backend.callback_run import CALLBACK_OPTION
from tai42_kit.backend.follow_up import task_follow_up
from tai42_kit.utils.schedule_subject import FOLLOW_UP_ARG

#: The task options of the sync and async branch tools every backend honours, by name and annotation.
BACKEND_TASK_OPTS: dict[str, Any] = {
    "countdown": int | None,  # Seconds to wait before the job may run.
    "expires": str | float | None,  # Seconds the queued job stays runnable.
    "eta": str | None,  # ISO-format datetime the job may run from.
    CALLBACK_OPTION: CallbackSchema | None,
    "queue": str | None,  # Worker queue label (tai42_kit.backend.queue_labels); None = the settings queue.
}

#: The schedule branch tool's own arguments: the schedule's name and its cadence.
SCHEDULE_OPTS: dict[str, Any] = {
    SCHEDULE_NAME_KEY: str,
    SCHEDULE_CADENCE_KEY: dict[str, Any],
}


def split_task_options(kwargs: dict[str, Any], opts: Iterable[str]) -> dict[str, Any]:
    """Pop every option named in ``opts`` out of ``kwargs``; return those the caller gave a value.

    An option whose value is ``None`` was not given and is dropped; every other value, a falsy
    one included, is kept.
    """
    taken = {key: kwargs.pop(key) for key in opts if key in kwargs}
    return {key: value for key, value in taken.items() if value is not None}


def take_callback(options: dict[str, Any], kwargs: dict[str, Any]) -> CallbackSchema | None:
    """Pop the callback out of the split ``options``; carry onto it what its follow-up job needs.

    A callback given as a plain mapping is validated into a :class:`CallbackSchema` (an invalid
    one raises ``ValidationError``). ``kwargs`` are the job's prepared kwargs: the forwarded door
    pair the follow-up job needs is read from them
    (:func:`~tai42_kit.backend.callback.carry_forwarded_fire`). The callback is stamped onto them
    too, as what follows the task's run where it pauses (:func:`~tai42_kit.backend.follow_up.task_follow_up`).
    """
    raw = options.pop(CALLBACK_OPTION, None)
    if raw is None:
        return None
    callback = raw if isinstance(raw, CallbackSchema) else CallbackSchema.model_validate(raw)
    carry_forwarded_fire(callback, kwargs)
    kwargs[FOLLOW_UP_ARG] = task_follow_up(callback, options.get("queue")).model_dump(mode="json")
    return callback


def read_task_timing(options: dict[str, Any]) -> dict[str, Any]:
    """Return the split ``options`` with the timing options read into the values every door receives.

    ``eta`` becomes an aware :class:`~datetime.datetime` (an ISO text without an offset is read
    as UTC); ``countdown`` and ``expires`` become seconds as a ``float``. Given both, ``eta`` wins
    and ``countdown`` is dropped. A value that does not read raises ``ValueError`` naming the
    option. Every other option passes through unchanged.
    """
    timed = dict(options)
    if "eta" in timed:
        timed.pop("countdown", None)
        timed["eta"] = _read_eta(timed["eta"])
    for name in ("countdown", "expires"):
        if name in timed:
            timed[name] = _read_seconds(name, timed[name])
    return timed


def _read_eta(value: Any) -> datetime:
    """Read ``value`` as an ISO-format datetime, aware; one without an offset is UTC."""
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"task option 'eta' must be an ISO-format datetime, got {value!r}") from exc
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _read_seconds(name: str, value: Any) -> float:
    """Read ``value`` as a number of seconds."""
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"task option {name!r} must be a number of seconds, got {value!r}") from exc
