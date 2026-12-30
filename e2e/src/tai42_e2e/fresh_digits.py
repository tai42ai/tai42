"""Numbers no other case holds."""

from __future__ import annotations

import uuid


def fresh_digits(count: int) -> str:
    """``count`` digits, the first never zero: an account or a person of one case alone."""
    low = 10 ** (count - 1)
    return str(low + uuid.uuid4().int % (9 * low))


def as_typed(digits: str) -> str:
    """A phone number's ``digits``, twelve or more of them, as a person types the number."""
    return f"+{digits[:4]} ({digits[4:7]}) {digits[7:10]}-{digits[10:]}"


__all__ = ["as_typed", "fresh_digits"]
