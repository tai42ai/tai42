"""The serialized size of a JSON value."""

from __future__ import annotations

import json


def json_size_bytes(value: object) -> int:
    """The length of ``value``'s compact JSON text in UTF-8 bytes, every letter counted as it is.

    A value with no JSON form raises ``TypeError``, a number that is not finite ``ValueError``.
    """
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
