"""The worker bus the boot manifest read builds, for a test that uses the app without that read."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from tai42_skeleton.app.bus.models import WorkerKind


@contextmanager
def bus_built_as_the_boot_read(app: Any) -> Iterator[None]:
    """``app`` holding the serve worker's bus ``read_boot_manifest`` builds, when it holds none, until the exit.

    A bus already on ``app`` stays, and stays after the exit.
    """
    built = app._bus is None
    if built:
        app._bus = app._build_bus(WorkerKind.serve)
    try:
        yield
    finally:
        if built:
            app._bus = None
