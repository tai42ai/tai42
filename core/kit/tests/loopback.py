"""Loopback addresses the socket tests dial."""

from __future__ import annotations

import socket


def closed_loopback_port() -> int:
    """A loopback port that nothing listens on — a connect to it is refused at once."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
