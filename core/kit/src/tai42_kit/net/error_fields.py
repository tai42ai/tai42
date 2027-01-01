"""The text of a remote server's JSON error object, for an error message."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

_MAX_CHARS = 500


def error_fields_text(body: Mapping[str, Any], names: Sequence[str]) -> str:
    """The fields ``names`` of ``body`` as ``name=<value>`` tokens in the order of ``names``, one space between.

    A list or an object is written as compact JSON with sorted keys, any other value as its ``repr``. A
    field ``body`` lacks is left out, and the whole is cut to 500 characters.
    """
    tokens: list[str] = []
    for name in names:
        if name not in body:
            continue
        value = body[name]
        if isinstance(value, (list, dict)):
            text = json.dumps(value, sort_keys=True, separators=(",", ":"))
        else:
            text = repr(value)
        tokens.append(f"{name}={text}")
    return " ".join(tokens)[:_MAX_CHARS]
