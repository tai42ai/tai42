"""Concrete ``AppBackup`` registry behind the ``app.backup`` facet.

A section is a named ``(exporter, importer)`` pair plus a ``secret`` flag, stored
in registration order. An exporter may be sync or async; :meth:`export_section`
returns its result verbatim (a coroutine for an async section) without awaiting —
pure name-to-callable dispatch, and the caller awaits. An importer is awaited and
its result VALIDATED against :class:`BackupSectionReport`: a wrong shape, or content
with no JSON, raises :class:`BackupSectionReportError` naming the section rather than
reaching the platform as an opaque object it digs keys out of. An importer keeps the
report it is filling (:func:`~tai42_kit.backup.report.section_report`), so one that raises part-way still
answers what it had done, its error added.

The per-import ``skip``/``overwrite`` mode is no part of the ``import_section`` signature
(which is the vendor-neutral contract shape): :func:`import_mode` binds it for a whole
import, each mode-aware importer reads it via
:func:`~tai42_kit.backup.import_mode.current_import_mode`.
An importer may defer part of its section to the import's end (:func:`defer_to_import_end`),
past every section registered after it, whether or not those were selected.
The payloads of the sections an import restores ride a contextvar the same way
(:func:`restoring`), so a check made while one section imports can read what another
section of the same import restores (:func:`restored_view`), made once per import.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from tai42_contract.backend import ScheduleImportMode
from tai42_contract.backup import BackupSectionInfo, BackupSectionReport
from tai42_kit.backup.import_mode import bound_import_mode
from tai42_kit.backup.import_mode import current_import_mode as current_import_mode
from tai42_kit.backup.report import keeping_report, section_report

from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.utils.finite_json import readable_model_json

logger = logging.getLogger(__name__)

# Per keyed record: ``skip`` leaves an existing record untouched, ``overwrite``
# upserts it; new records are created under both. One mode set for every section,
# the scheduling protocol's import mode included.
BackupMode = ScheduleImportMode

#: The rest of a section an importer defers to the import's end; it adds what it restores to the report it is handed.
DeferredImport = Callable[[BackupSectionReport], Awaitable[None]]

_deferred_imports: ContextVar[list[tuple[str, DeferredImport]] | None] = ContextVar(
    "tai42_backup_deferred_imports", default=None
)


@dataclass(frozen=True)
class _Restore:
    """The payloads one import restores, by section name, and the views made of them so far."""

    sections: Mapping[str, Any]
    views: dict[str, Any] = field(default_factory=dict)


_restoring: ContextVar[_Restore | None] = ContextVar("tai42_backup_restoring", default=None)


class BackupSectionReportError(ValueError):
    """An importer returned a value that is not a valid ``BackupSectionReport``, or one with no JSON.

    Raised by :meth:`BackupRegistry.import_section` naming the section, so the
    restore route reports it under that section's errors exactly as it does a
    raising importer — never a silently mis-shaped report reaching the platform.
    """


def _empty_report() -> BackupSectionReport:
    """A zeroed report for a mode-aware section, kept, its ``details`` carrying a ``skipped_existing`` tally.

    ``skipped`` counts per-record REJECTIONS (invalid/unauthorized, each also in
    ``errors``); ``details["skipped_existing"]`` counts records left untouched under
    ``skip`` mode — a clean skip, never an error.
    """
    return section_report(BackupSectionReport(details={"skipped_existing": 0}))


@contextmanager
def import_mode(mode: BackupMode) -> Iterator[None]:
    """Bind ``mode`` and an empty deferred list for the duration of one import, restoring the prior values after."""
    token = _deferred_imports.set([])
    try:
        with bound_import_mode(mode):
            yield
    finally:
        _deferred_imports.reset(token)


def defer_to_import_end(section: str, step: DeferredImport) -> None:
    """Run ``step`` over ``section``'s report once every selected section of the import in progress has run.

    Raises ``RuntimeError`` outside an import (:func:`import_mode`): nothing would run it.
    """
    deferred = _deferred_imports.get()
    if deferred is None:
        raise RuntimeError(f"backup section {section!r} deferred part of its import outside an import")
    deferred.append((section, step))


def take_deferred_imports() -> list[tuple[str, DeferredImport]]:
    """The steps the import in progress deferred, in the order deferred, each once.

    Raises ``RuntimeError`` outside an import.
    """
    deferred = _deferred_imports.get()
    if deferred is None:
        raise RuntimeError("no backup import is in progress")
    taken = list(deferred)
    deferred.clear()
    return taken


@contextmanager
def restoring(sections: Mapping[str, Any]) -> Iterator[None]:
    """Bind the payload of each section one import restores, by section name, for the duration of that import."""
    token = _restoring.set(_Restore(MappingProxyType(dict(sections))))
    try:
        yield
    finally:
        _restoring.reset(token)


async def restored_view[View](name: str, build: Callable[[Any], Awaitable[View]]) -> View | None:
    """What ``build`` makes of the payload the import in progress restores for section ``name``.

    ``None`` outside an import or when it restores no ``name``. Made on the first call of the
    import and answered from then on, so it reflects the store as the import found it.
    """
    restore = _restoring.get()
    if restore is None or name not in restore.sections:
        return None
    if name not in restore.views:
        restore.views[name] = await build(restore.sections[name])
    return restore.views[name]


@dataclass(frozen=True)
class _Section:
    """One registered section: its name, exporter/importer pair, and secrecy."""

    name: str
    exporter: Callable[[], Any]
    importer: Callable[[Any], Any]
    secret: bool


def _checked_report(name: str, result: Any) -> BackupSectionReport:
    """``result`` as section ``name``'s report, a report instance validated again: its fields change after it is made.

    Raises :class:`BackupSectionReportError` naming the section for one that is not valid or has no JSON.
    """
    try:
        fields = result.model_dump(warnings=False) if isinstance(result, BackupSectionReport) else result
        report = BackupSectionReport.model_validate(fields)
        readable_model_json(report, "it")
    except ValueError as exc:
        raise BackupSectionReportError(f"backup section {name!r} importer returned an invalid report: {exc}") from exc
    return report


class BackupRegistry:
    """Ordered registry of named backup sections (``tai42_contract.app.AppBackup``)."""

    def __init__(self) -> None:
        """Create an empty registry."""
        # Insertion-ordered: ``sections()`` reports registration order.
        self._sections: dict[str, _Section] = {}

    def register_section(
        self,
        name: str,
        exporter: Callable[[], Any],
        importer: Callable[[Any], Any],
        *,
        secret: bool = False,
    ) -> None:
        """Register a section under ``name``.

        A duplicate name raises rather than silently overwrite an existing section.
        """
        if name in self._sections:
            raise ValueError(f"backup section {name!r} is already registered")
        self._sections[name] = _Section(name=name, exporter=exporter, importer=importer, secret=secret)

    def sections(self) -> list[BackupSectionInfo]:
        """Every registered section as a ``BackupSectionInfo``, in registration order."""
        return [BackupSectionInfo(name=section.name, secret=section.secret) for section in self._sections.values()]

    def export_section(self, name: str) -> Any:
        """Run ``name``'s exporter and return its payload. Unknown name raises."""
        return self._require(name).exporter()

    async def import_section(self, name: str, payload: Any) -> BackupSectionReport:
        """Run ``name``'s importer over ``payload`` and return its validated report.

        Awaits an async importer, then validates the result against :class:`BackupSectionReport`. An
        importer that raises after it kept its report (:func:`~tai42_kit.backup.report.section_report`)
        answers that report with the error added; one that kept none raises. An unknown name raises; a
        result that is not a valid report, or has no JSON, raises :class:`BackupSectionReportError`
        naming the section.
        """
        importer = self._require(name).importer
        with keeping_report() as kept:
            try:
                result = importer(payload)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:
                if kept.report is None:
                    raise
                text = error_text(exc)
                logger.warning("backup import of section %r failed part-way: %s", name, text, exc_info=True)
                result = kept.report
                result.errors.append(text)
        return _checked_report(name, result)

    def _require(self, name: str) -> _Section:
        try:
            return self._sections[name]
        except KeyError:
            raise KeyError(f"unknown backup section: {name!r}") from None
