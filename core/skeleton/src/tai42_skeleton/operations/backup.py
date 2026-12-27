"""Backup/restore operations — list the sections and import a backup document.

Two operations over the live ``tai42_app.backup`` registry (host sections plus any
a plugin registered), each running its subsystem's export/import through a thin pair.

* ``list_sections`` returns the registered sections as ``{name, secret}``.
* ``import_backup`` imports each SELECTED section and collects a per-section report.
  The selection is a SET, replayed in REGISTRATION (dependency) order, never the
  caller's list order. A ``version`` other than 1 is a loud 400; an unknown, absent, or
  failing section carries its error in the report and makes ``ok: false`` — none is a
  transport error, the request being well-formed. Destructive AND authority-changing
  (a restore can mint keys / replace policy), so off the default MCP surface (tier 2)
  and reload-gated.

The export door is a downloadable-attachment route, so it stays a handler in the
router and reaches these shared helpers from here.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from pydantic import BaseModel
from tai42_contract.app import tai42_app
from tai42_contract.app.responses import FanoutSummary
from tai42_contract.backup import BackupSectionReport

from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.app.bus.ops import ClearTemplateCache
from tai42_skeleton.backup.registry import BackupMode, import_mode, restoring, take_deferred_imports
from tai42_skeleton.operations import BadRequestError, operation
from tai42_skeleton.operations._broadcast import broadcast, fleet_fanout
from tai42_skeleton.operations.response_models.backup import BackupImportResult, BackupSectionListing
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)

_DOCUMENT_VERSION = 1

# The restore section whose store the compiled-template cache shadows. A restore of it
# rewrites keys on THIS worker only, so the fleet's compiled caches (and any forking
# backend's prefork children) go stale until the eviction below fans out.
_STORAGE_SECTION = "storage"


class BackupImport(BaseModel):
    """Import request: a backup ``document``, the section names to import, and the per-record ``mode``."""

    document: dict[str, Any]
    sections: list[str]
    # Per keyed record: ``skip`` (default) leaves an existing record untouched,
    # ``overwrite`` upserts it. Mode-less sections (manifest, env, tokens) ignore it.
    mode: BackupMode = "skip"


async def _maybe_await(value: Any) -> Any:
    """Await ``value`` when a section's exporter/importer was async; a sync one returns directly."""
    if inspect.isawaitable(value):
        return await value
    return value


def _registered_section_names() -> set[str]:
    return {info.name for info in tai42_app.backup.sections()}


def _import_order(requested: list[str]) -> list[str]:
    """Return ``requested`` replayed in REGISTRATION order, unknown names appended so each still gets a report.

    The list is a SET, and registration order is a declared DEPENDENCY order (e.g.
    ``storage`` and ``access_control`` before ``webhooks``, whose importer decides records
    against both live stores). Replaying in the caller's order would make one document
    produce different stored state depending only on how the name list was typed.
    """
    registered = [info.name for info in tai42_app.backup.sections()]
    selected = list(dict.fromkeys(requested))
    known = set(registered)
    return [name for name in registered if name in selected] + [name for name in selected if name not in known]


@operation(summary="List backup sections", tags=["backup"], response_model=BackupSectionListing)
async def list_sections() -> list:
    """List the registered backup sections as ``{name, secret}`` entries."""
    return [{"name": info.name, "secret": info.secret} for info in tai42_app.backup.sections()]


@operation(
    summary="Import a backup document",
    tags=["backup"],
    destructive=True,
    authority_changing=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError],
    request_model=BackupImport,
    response_model=BackupImportResult,
)
async def import_backup(document: dict[str, Any], sections: list[str], mode: BackupMode = "skip") -> Any:
    """Import each SELECTED section of ``document`` in registration order and return a per-section report.

    ``mode`` is the per-record policy (``skip`` or ``overwrite``). A ``version`` other than 1
    raises ``BadRequestError``; an unknown, absent, or failing section carries its error in
    the report and makes ``ok`` false. The part of a section its importer defers runs after
    every selected section, in that section's report. A section that fails part-way reports what it
    did before it failed, its error added. A section whose restore rolled a worker recycle (a manifest
    or env section changing a recycle-class key) carries the roll in its ``recycle``, also when the
    change landed but its fleet propagation failed; when that roll converged with this worker
    needing its own restart, this worker recycles itself after replying. A section whose roll was
    deferred to the bus member a bounded run acts for (a dispatched job's budget, an armed turn
    budget) — handed off, or one that may have been sent with its answer not known — carries
    ``roll_deferred`` set and ``roll_deferred_to`` naming that member instead.
    """
    # The envelope shape is validated at the HTTP edge; the document CONTENT (version,
    # its sections map) is the operation's own validation, raising ``BadRequestError``.
    if document.get("version") != _DOCUMENT_VERSION:
        raise BadRequestError(f"unsupported backup document version: {document.get('version')!r}")
    document_sections = document.get("sections")
    if not isinstance(document_sections, dict):
        raise BadRequestError("document must contain a 'sections' object")

    registered = _registered_section_names()
    reports: dict[str, BackupSectionReport] = {}
    # One mode for the whole import, and the payloads of the sections it restores, read from the
    # request-scoped context (the ``import_section`` seam carries neither).
    restored = {name: document_sections[name] for name in sections if name in registered and name in document_sections}
    with import_mode(mode), restoring(restored):
        for name in _import_order(sections):
            if name not in registered:
                # Unknown section in a well-formed request — a report error, not a transport failure.
                reports[name] = _absent_section_report(f"unknown section: {name!r}")
                continue
            if name not in document_sections:
                reports[name] = _absent_section_report(f"section {name!r} is not present in the backup document")
                continue
            try:
                report = await tai42_app.backup.import_section(name, document_sections[name])
            except Exception as exc:
                # An importer that kept no report before it raised, or one whose report is not
                # valid: reported with its message alone. Logged too, so a genuine code bug is
                # visible server-side.
                text = error_text(exc)
                logger.warning("backup import of section %r failed: %s", name, text, exc_info=True)
                reports[name] = _absent_section_report(text)
                continue
            reports[name] = report
        for name, step in take_deferred_imports():
            try:
                await step(reports[name])
            except Exception as exc:
                # The part of the section restored before the deferral stands; the rest fails loudly.
                text = error_text(exc)
                logger.warning("backup import of section %r failed at its deferred part: %s", name, text, exc_info=True)
                reports[name].errors.append(text)
        storage = reports.get(_STORAGE_SECTION)
        if storage is not None and (storage.created or storage.updated):
            await _evict_restored_templates(storage)

    return BackupImportResult(ok=not any(report.errors for report in reports.values()), sections=reports)


async def _evict_restored_templates(storage: BackupSectionReport) -> None:
    """Drop every worker's compiled templates after a storage restore, its fan-out or its failure on ``storage``.

    The storage importer wrote the store on THIS worker with a local-only evict; a restore rewriting
    many keys drops every worker's compiled cache in one broadcast rather than per key (cheaper, and
    on a forking backend it turns the prefork pool over once — matching reload semantics). A failed
    broadcast is the section's error: the restore stands and every section is still answered.
    """
    try:
        storage.fanout = await _evict_templates_fleetwide()
    except Exception as exc:
        text = error_text(exc)
        logger.warning("the template eviction after a backup import failed: %s", text, exc_info=True)
        storage.errors.append(text)


async def _evict_templates_fleetwide() -> FanoutSummary:
    """Broadcast a ``clear_template_cache`` so every worker cold-starts its compiled cache after a restore.

    Returns the per-worker fan-out summary.
    """
    manager = tai42_app.storage.resource_manager

    async def _apply() -> None:
        manager.clear_cache()

    fleet = FleetResult.model_validate(await broadcast(ClearTemplateCache(op="clear_template_cache"), None, _apply))
    return FanoutSummary.model_validate(fleet_fanout(fleet))


def _absent_section_report(error: str) -> BackupSectionReport:
    """Return a zero-count section report carrying a single ``error``.

    For a section that is unknown, absent, or whose importer answered no report. A plain
    :class:`BackupSectionReport` with one error, so the per-section reports are uniform.
    """
    return BackupSectionReport(errors=[error])
