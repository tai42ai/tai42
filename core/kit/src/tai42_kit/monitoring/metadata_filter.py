"""A ``MonitoringFilter.metadata`` match against a record's decoded producer metadata."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import orjson

__all__ = ["metadata_matches"]


def metadata_matches(metadata: Mapping[str, Any] | None, wanted: Mapping[str, str]) -> bool:
    """Whether every ``wanted`` entry equals the string form of the same key's value in ``metadata``.

    A string's form is itself; any other value's is its compact JSON text, the form the writer records it in.
    """
    present = metadata or {}
    return all(key in present and _string_form(present[key]) == value for key, value in wanted.items())


def _string_form(value: Any) -> str:
    return value if isinstance(value, str) else orjson.dumps(value).decode()
