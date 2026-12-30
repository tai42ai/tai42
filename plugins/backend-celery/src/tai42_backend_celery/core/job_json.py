"""The JSON every message of this backend is written in: its tasks, their results, the events and the control replies.

Data stays data: a mapping is read back as the mapping it is, whatever its keys. The typed ends of a run
(:data:`~tai42_kit.backend.job_end.TYPED_ENDS`) are named beside the message with their place in it, and are read back
as themselves; any other model is written as its fields.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, Final

from celery import Celery
from kombu.serialization import register
from pydantic import BaseModel
from tai42_kit.backend.job_end import revived_end, typed_end_name

#: The serializer's name, and the content type its messages carry.
JOB_JSON: Final = "tai-job-json"
JOB_JSON_CONTENT_TYPE: Final = "application/x-tai-job-json"


def _typed_ends(value: Any, place: tuple[str | int, ...] = ()) -> Iterator[tuple[tuple[str | int, ...], str]]:
    """Each typed end in ``value``: the keys and indexes that lead to it, and its name."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _typed_ends(item, (*place, key))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            yield from _typed_ends(item, (*place, index))
    elif (name := typed_end_name(value)) is not None:
        yield place, name


def write_job_json(message: Any) -> str:
    """``message`` as JSON text, the typed ends in it named beside it.

    A model is written as its fields; any other value JSON does not know raises ``TypeError``.
    """
    typed_met = False

    def fields(value: Any) -> Any:
        nonlocal typed_met
        if not isinstance(value, BaseModel):
            raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")
        typed_met = typed_met or typed_end_name(value) is not None
        return value.model_dump(mode="json")

    text = json.dumps(message, default=fields)
    # Most messages hold no typed end, and are not walked for one.
    typed = json.dumps(list(_typed_ends(message)) if typed_met else [])
    return f'{{"message": {text}, "typed": {typed}}}'


def read_job_json(text: str) -> Any:
    """The message :func:`write_job_json` wrote as ``text``."""
    written = json.loads(text)
    for place, name in written["typed"]:
        *outer, last = ("message", *place)
        holder = written
        for step in outer:
            holder = holder[step]
        holder[last] = revived_end(name, holder[last])
    return written["message"]


def configure_job_json(app: Celery) -> None:
    """Have ``app`` write its messages as job JSON, and read those and Celery's own JSON."""
    register(JOB_JSON, write_job_json, read_job_json, content_type=JOB_JSON_CONTENT_TYPE, content_encoding="utf-8")
    content_types = ["application/json", JOB_JSON_CONTENT_TYPE]
    app.conf.update(
        task_serializer=JOB_JSON,
        result_serializer=JOB_JSON,
        event_serializer=JOB_JSON,
        accept_content=content_types,
        result_accept_content=content_types,
    )
