"""A harness server held for a fixture's life: started, yielded, and stopped at the fixture's end."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Protocol


class Startable(Protocol):
    """A server started and stopped by plain calls."""

    def start(self) -> None: ...

    def stop(self) -> None: ...


def started[S: Startable](server: S) -> Iterator[S]:
    """Start ``server``, yield it, and stop it at the fixture's end."""
    server.start()
    try:
        yield server
    finally:
        server.stop()


__all__ = ["Startable", "started"]
