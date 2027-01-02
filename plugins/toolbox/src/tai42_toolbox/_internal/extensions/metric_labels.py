"""The labels a person gives the ``prometheus_metrics`` tool extension: their settings, and their values for one call.

A label's value is a fixed text, or ``{"jq": <program>}``, run over the call's arguments. The settings belong to no
person, so a program is given no one's view of the jq library: it calls jq's own functions.

Needs jq (the ``prometheus`` extra brings it); the module fails loudly at import with an install hint when it is absent.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import logging
from collections import deque
from collections.abc import Iterator, Mapping
from typing import Any

from pydantic import BaseModel
from pydantic_core import to_jsonable_python
from tai42_contract.secrets import mask_secrets
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, expression_annotation
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.error_text import error_text

try:
    importlib.import_module("jq")
except ImportError as exc:
    raise ImportError(
        "The 'prometheus_metrics' tool extension needs the jq library. "
        "Install it with: pip install 'tai42-toolbox[prometheus]'"
    ) from exc

logger = logging.getLogger(__name__)

#: A label's value as its settings hold it: the text itself, or the program that reads it.
type LabelSetting = str | dict[str, str]

LABELS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "Labels",
    "description": "Labels every metric of the tool carries beside title, name and runtime, each under its key.",
    "additionalProperties": {
        "anyOf": [
            {"type": "string", "title": "Fixed text"},
            {
                "type": "object",
                "title": "Read from the call",
                "properties": {
                    "jq": {
                        "type": "string",
                        "title": "Expression",
                        "description": "A jq expression over the call's arguments.",
                        EXPRESSION_ANNOTATION_KEY: expression_annotation(
                            label="label",
                            blurb="the arguments of the call, by name",
                            returns="the label's value; one that is no text is written as JSON",
                            caveats=["null, no output or an error leaves the label empty and logs a warning"],
                        ),
                    }
                },
                "required": ["jq"],
                "additionalProperties": False,
            },
        ]
    },
}


async def label_values(
    labels: Mapping[str, LabelSetting], arguments: Mapping[str, Any], tool_name: str
) -> dict[str, str]:
    """The value of each of ``labels`` for a call of ``tool_name`` with ``arguments``.

    A label whose value the call does not give is empty, which Prometheus reads as a label that is not there, and a
    warning says why: the call and its numbers hold without it.
    """
    payload: Any = None
    unwritten: str | None = None
    if not all(isinstance(setting, str) for setting in labels.values()):
        try:
            payload = _written(arguments)
        except Exception as exc:
            unwritten = error_text(exc)
    values: dict[str, str] = {}
    for key, setting in labels.items():
        if isinstance(setting, str):
            values[key] = setting
            continue
        value, reason = (None, unwritten) if unwritten is not None else await _read(setting["jq"], payload)
        if value is None:
            logger.warning("the metric label %r of tool %r could not be read and is empty: %s", key, tool_name, reason)
        values[key] = value or ""
    return values


def _written(arguments: Mapping[str, Any]) -> Any:
    """``arguments`` as the JSON a program reads, without those that can be read once.

    Writing down such a value uses it up, and the tool is still to read it.
    """
    readable = {name: value for name, value in arguments.items() if not _holds_read_once(value)}
    return to_jsonable_python(mask_secrets(readable), fallback=str)


async def _read(program: str, payload: Any) -> tuple[str | None, str]:
    """The label text ``program`` reads from ``payload``; where it reads none, ``None`` and why."""
    try:
        with pinned(NO_LIBRARY):
            value = await run_jq_first(program, payload, default=None)
    except Exception as exc:
        return None, error_text(exc)
    if value is None:
        return None, "the call holds no such value, or one that can be read only once and is left to the tool"
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), ""


def _holds_read_once(value: Any) -> bool:
    """Whether ``value`` is an iterator or holds one where its JSON form is written from."""
    if isinstance(value, Iterator):
        return True
    if isinstance(value, Mapping):
        return any(map(_holds_read_once, value.values()))
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return any(map(_holds_read_once, value))
    if isinstance(value, BaseModel):
        held = [*(getattr(value, name) for name in type(value).model_fields), *(value.model_extra or {}).values()]
        return any(map(_holds_read_once, held))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return any(_holds_read_once(getattr(value, field.name)) for field in dataclasses.fields(value))
    return False
