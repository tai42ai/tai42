"""What a host name is, and what an address is, for every domain a publication is served under."""

from __future__ import annotations

import re
from ipaddress import ip_address
from typing import Final

_HOST_NAME_MAX_CHARS: Final = 253
_LABEL: Final = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
# The last label starts with a letter, which keeps every IPv4 form out (``127.0.0.1``, ``127.1``, ``0x7f.1``).
_HOST_NAME: Final = re.compile(rf"(?:{_LABEL}\.)*(?=[A-Za-z]){_LABEL}")


def is_host_name(value: str) -> bool:
    """Whether ``value`` is a bare ASCII host name in any letter case.

    A scheme, a port, a path, a trailing dot and an IP literal are none.
    """
    return len(value) <= _HOST_NAME_MAX_CHARS and _HOST_NAME.fullmatch(value) is not None


def is_ip_literal(host: str) -> bool:
    """Whether ``host`` is an IPv4 address or an IPv6 address without its brackets."""
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


__all__ = ["is_host_name", "is_ip_literal"]
