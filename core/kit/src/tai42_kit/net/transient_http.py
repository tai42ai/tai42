"""Reading an HTTP answer as a transient failure: its status, and the wait its ``Retry-After`` asks for.

Pure functions over the status and the header text; the retry policy (caps, attempts, backoff) is the caller's.
"""

from __future__ import annotations

import email.utils
import time
from datetime import UTC

__all__ = ["is_transient_status", "retry_after_seconds"]


def retry_after_seconds(value: str | None) -> float | None:
    """The seconds a ``Retry-After`` value asks the client to wait; ``None`` when the header is absent.

    Reads both RFC 9110 forms: delta-seconds, and an HTTP-date taken relative to now and floored at 0. Any other
    value raises ``ValueError``.
    """
    if value is None:
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        return float(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Retry-After {value!r} is neither delta-seconds nor an HTTP-date") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - time.time())


def is_transient_status(status: int) -> bool:
    """Whether an answer with ``status`` may succeed when sent again: 408, 429 or any 5xx."""
    return status in (408, 429) or 500 <= status <= 599
