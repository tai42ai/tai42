"""The marker of the platform's own export of every stored schedule.

``backend_export_schedules`` answers every schedule's whole definition — every owner's, private ones
among them, with their arguments and ``runs_as`` pair. Only an in-process platform reader enters it:
the backup export and the readers that must see every schedule naming a record. Each lays
:func:`platform_schedule_export` around its one ``run_tool``; a caller who names the tool directly at
the run-tool/MCP edge reaches it with no marker on the stack and is refused.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# A contextvar so the marker flows through the in-process dispatch (and a thread-offloaded one's
# copied context).
_platform_schedule_export: ContextVar[bool] = ContextVar("tai42_platform_schedule_export", default=False)


class DirectScheduleExportError(PermissionError):
    """The schedule export was dispatched directly, outside the platform's own export."""


@contextmanager
def platform_schedule_export() -> Iterator[None]:
    """Mark the wrapped dispatch as the platform's own export of every stored schedule."""
    token = _platform_schedule_export.set(True)
    try:
        yield
    finally:
        _platform_schedule_export.reset(token)


def assert_platform_schedule_export() -> None:
    """Refuse a schedule export entered outside :func:`platform_schedule_export`."""
    if not _platform_schedule_export.get():
        raise DirectScheduleExportError(
            "the schedule export answers every stored schedule and is the platform's own read; "
            "it was dispatched directly"
        )


__all__ = ["DirectScheduleExportError", "assert_platform_schedule_export", "platform_schedule_export"]
