"""The report a backup section's importer is filling, kept so that a restore failing part-way still answers it.

An importer hands its report to :func:`section_report` as it makes it. The host runs the importer inside
:func:`keeping_report` and, when it raises, answers what was kept with the error added.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from tai42_contract.backup import BackupSectionReport


@dataclass
class KeptReport:
    """What one importer's run kept: the report it is filling, ``None`` until it has made one."""

    report: BackupSectionReport | None = None


_kept: ContextVar[KeptReport | None] = ContextVar("tai42_backup_kept_report", default=None)


@contextmanager
def keeping_report() -> Iterator[KeptReport]:
    """Keep the report of the importer run inside the block; a block inside another keeps its own."""
    kept = KeptReport()
    token = _kept.set(kept)
    try:
        yield kept
    finally:
        _kept.reset(token)


def section_report(report: BackupSectionReport) -> BackupSectionReport:
    """``report``, kept as the running importer's: answered with the error added when the importer raises.

    Kept only where what it counts stands after a raise: an importer that writes in one transaction keeps its
    report once that has committed. Outside :func:`keeping_report` nothing is kept.
    """
    kept = _kept.get()
    if kept is not None:
        kept.report = report
    return report


__all__ = ["KeptReport", "keeping_report", "section_report"]
