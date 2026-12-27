"""The mode of the backup import in progress: what a section's importer does with a record the server already holds.

The host binds it with :func:`bound_import_mode` for a whole import; an importer reads it with
:func:`current_import_mode`. Under ``skip`` an importer leaves a standing record as it is, under
``overwrite`` it replaces it; a new record is created under both.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.backend import ScheduleImportMode

_import_mode: ContextVar[ScheduleImportMode] = ContextVar("tai42_backup_import_mode", default="skip")


def current_import_mode() -> ScheduleImportMode:
    """The mode of the import in progress, or ``skip`` outside an import."""
    return _import_mode.get()


@contextmanager
def bound_import_mode(mode: ScheduleImportMode) -> Iterator[None]:
    """Bind ``mode`` for the import run inside the block, restoring the prior mode after."""
    token = _import_mode.set(mode)
    try:
        yield
    finally:
        _import_mode.reset(token)


__all__ = ["bound_import_mode", "current_import_mode"]
