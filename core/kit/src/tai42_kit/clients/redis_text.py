"""A Redis reply as text, whichever way its client is set to decode."""

from __future__ import annotations


def redis_text(value: bytes | bytearray | str) -> str:
    """``value`` as text: a client that decodes its replies gives it as it is, any other as UTF-8 bytes."""
    return value.decode() if isinstance(value, (bytes, bytearray)) else value
