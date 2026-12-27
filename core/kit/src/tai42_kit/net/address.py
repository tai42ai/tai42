"""Which address a server-side request can be sent to."""

from __future__ import annotations

import httpx

_MAX_PORT = 65535


def usable_address(url: str | httpx.URL) -> httpx.URL | None:
    """``url`` parsed, or ``None`` where it does not parse, its host does not decode or its port is out of range."""
    try:
        parsed = httpx.URL(url)
        # httpx decodes an encoded host name only where the name is read, and takes a port of any size.
        _ = parsed.host
    except (httpx.InvalidURL, UnicodeError):
        return None
    return parsed if parsed.port is None or 0 <= parsed.port <= _MAX_PORT else None
