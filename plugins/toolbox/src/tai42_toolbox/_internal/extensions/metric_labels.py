"""The labels a person gives the ``prometheus_metrics`` tool extension: their settings, and their values for one call.

A label's value is a fixed text, or ``{"jq": <program>}``, run over the call's arguments. The settings belong to no
person, so a program is given no one's view of the jq library: it calls jq's own functions.

Needs jq (the ``prometheus`` extra brings it); the module fails loudly at import with an install hint when it is absent.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from pydantic_core import to_jsonable_python
from tai42_contract.secrets import mask_secrets
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, expression_annotation
from tai42_kit.utils.data import run_jq_first
from tai42_kit.utils.data.jq_library import NO_LIBRARY, pinned
from tai42_kit.utils.error_text import error_text

try:
    import jq  # noqa: F401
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
    return {
        key: setting if isinstance(setting, str) else await _read(key, setting["jq"], arguments, tool_name)
        for key, setting in labels.items()
    }


async def _read(key: str, program: str, arguments: Mapping[str, Any], tool_name: str) -> str:
    try:
        payload = to_jsonable_python(mask_secrets(dict(arguments)), fallback=str)
        with pinned(NO_LIBRARY):
            value = await run_jq_first(program, payload, default=None)
    except Exception as exc:
        reason = error_text(exc)
    else:
        if value is not None:
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        reason = "the call holds no such value"
    logger.warning("the metric label %r of tool %r could not be read and is empty: %s", key, tool_name, reason)
    return ""
