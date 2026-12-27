"""The ``states`` backup section — the platform state store's export/import.

Registers a section on the host's ``AppBackup`` registry (through the contract facet
``tai42_app.backup``) so ``tai backup export/import`` — and the Studio backup screen —
carry a deployment's declarations, templates, attachments, records and subject aliases
across deployments. A template's jq file is a jq library file: the ``jq_library`` section
carries and restores it, before this one. The write-provenance ledger (``state_writes``) is
deliberately excluded — it is the audit of a running system, re-derived as writes land, never
restored.

``secret=False``: the payload is operator configuration plus the subject documents the
store holds; it carries no credentials.

EXPORT reads the store directly, each declaration with its composed ``effective_schema``. IMPORT
writes the configuration rows as the backup holds them through this section's own
``restore_configuration`` path, which renders no stored file and composes nothing (the
composition is the live doors'), and lands a state only as its backup composition; then the
section's ``restore_aliases`` / ``restore_records`` paths, each imported write stamped with the
completed origin. A refused row is REPORTED and skipped, with every row whose composition it
enters; every row it does not reach lands. A record refused for its person, its subject or its
document refuses every record of its state, and an alias naming a person being erased, or whose
state is not declared, every alias of its state; a row that is no object or names no state is refused
alone. A restore keeps one live record per subject: an alias over a subject that holds a record of
its own, an alias that would point a subject at itself, and a record whose subject is merged into
another are each refused alone, and every alias of the state is stored pointing straight at the
subject that survives. Under ``skip`` a stored row of any kind is left untouched and counted in its
``skipped_existing``, but a stored alias is moved on when the restore merges the subject it points
at. Order is load-bearing: the configuration
rows → aliases → records (a record needs its declared state).

FEATURE GATE: with the ``states`` component's database unbound the exporter answers an
EMPTY payload and the importer refuses loudly (restoring into a feature that cannot serve
it would silently strand it).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Any, Literal

from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.states.models import StateTemplateDocument, WriteOrigin
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.payload import BackupPayloadVersionError, read_payload_version
from tai42_kit.backup.report import section_report
from tai42_kit.utils.data.jq_library import pinned

from tai42_skeleton.conversations.persons import PersonErasingError
from tai42_skeleton.states.db import states_store_configured
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.states.store.restore import RestoreOutcome

_SECTION = "states"
_VERSION = 2

# What a malformed or service-refused entity raises: the state store's own error family, the
# refusal of a person being erased, and the shape errors a hand-edited payload produces. Never a
# bare ``Exception``.
_ENTITY_ERRORS = (StatesError, PersonErasingError, KeyError, TypeError, ValueError)

_RESTORE_ORIGIN = WriteOrigin(consumer="backup-restore")


def _concrete_states() -> Any:
    """The skeleton states facet, whose backup-only doors sit off the ``AppStates`` protocol."""
    from tai42_skeleton.app import instance

    return instance.app.states


async def export_states() -> dict[str, Any]:
    """The section exporter: every template, declaration, attachment, record and alias.

    An empty payload when the feature is off.
    """
    empty = {"version": _VERSION, "templates": [], "declarations": [], "attachments": [], "aliases": [], "records": []}
    if not states_store_configured():
        return empty
    store = PostgresStatesStore()
    states = _concrete_states()
    # An attach and a state's delete write under this lock: read under it, the configuration is of
    # one moment.
    async with states.attachments_lock():
        templates = [row["body"] for row in await store.list_templates()]
        attached = await store.list_all_attachments()
        declared = await store.list_declarations()
    declarations = [
        {
            "name": decl["name"],
            "description": decl.get("description") or "",
            "schema": decl["schema"],
            "subject_kinds": list(decl["subject_kinds"]),
            "default_subject_kind": decl["default_subject_kind"],
            "retention_days": decl.get("retention_days"),
            "effective_schema": decl["effective_schema"],
        }
        for decl in declared
    ]
    attachments = [
        {
            "state": attachment["state"],
            "template": attachment["template"],
            "path": list(attachment["path"]),
            "parameters": dict(attachment["parameters"] or {}),
            "declarations": dict(attachment["declarations"] or {}),
        }
        for attachment in attached
    ]
    aliases: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    for decl in declared:
        state = decl["name"]
        # A backup must not capture records that silently lack a held save.
        await states.drain_pending_saves(state, held="raise", scan="backup export")
        aliases.extend({"state": state, **alias} for alias in await store.list_aliases(state))
        records.extend({"state": state, **record} for record in await store.export_records(state))
    return {
        "version": _VERSION,
        "templates": templates,
        "declarations": declarations,
        "attachments": attachments,
        "aliases": aliases,
        "records": records,
    }


def _new_import_report() -> dict[str, Any]:
    """The zeroed per-entity tally the importer fills as each entity kind lands."""
    return {
        "templates": {"created": 0, "updated": 0, "skipped_existing": 0, "failed": 0},
        "declarations": {"created": 0, "updated": 0, "skipped_existing": 0, "failed": 0},
        "attachments": {"created": 0, "updated": 0, "skipped_existing": 0, "failed": 0},
        "aliases": {"restored": 0, "skipped_existing": 0, "failed": 0},
        "records": {"restored": 0, "skipped_existing": 0, "failed": 0},
        "errors": [],
    }


async def _import_rows(
    entity: Literal["aliases", "records"],
    payload: dict[str, Any],
    report: dict[str, Any],
    restore: Callable[..., Awaitable[RestoreOutcome]],
) -> None:
    """Restore the payload's ``entity`` rows state by state, each refusal counted and named in ``report``."""
    overwrite = current_import_mode() == "overwrite"
    tally = report[entity]
    rows_by_state: dict[str, list[dict[str, Any]]] = {}
    for index, entry in enumerate(payload.get(entity) or []):
        state = entry.get("state") if isinstance(entry, dict) else None
        if not isinstance(state, str):
            tally["failed"] += 1
            report["errors"].append(f"{entity} row {index}: not an object naming its state")
            continue
        rows_by_state.setdefault(state, []).append({k: v for k, v in entry.items() if k != "state"})
    for state, rows in rows_by_state.items():
        try:
            outcome = await restore(state, rows, origin=_RESTORE_ORIGIN, overwrite=overwrite)
        except _ENTITY_ERRORS as exc:
            tally["failed"] += len(rows)
            report["errors"].append(f"{entity} for state {state!r}: {exc}")
            continue
        tally["skipped_existing"] += outcome.skipped
        tally["failed"] += len(outcome.refused)
        tally["restored"] += len(rows) - outcome.skipped - len(outcome.refused)
        report["errors"].extend(f"{entity} for state {state!r}: {refusal}" for refusal in outcome.refused)


async def import_states(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: the configuration rows as the backup holds them, then aliases, then records.

    Rolls the per-entity outcomes into the typed section report: ``created`` sums each
    entity kind's newly-made rows (and the bulk-restored aliases/records), ``updated`` the
    replaced rows, ``skipped`` the per-entity REJECTIONS (each also in ``errors``). The
    full per-entity breakdown rides ``details``, a stored entity of any kind left untouched
    under ``skip`` in its ``skipped_existing``. A payload of any other version is refused. A store
    failure raises, the report of what landed before it kept.
    """
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    if not states_store_configured():
        raise RuntimeError(
            "cannot import the states section: bind the 'states' component's database to enable the feature"
        )
    tally = _new_import_report()
    try:
        await _import_entities(payload, tally)
    finally:
        report = section_report(_rolled_up(tally))
    return report


async def _import_entities(payload: dict[str, Any], tally: dict[str, Any]) -> None:
    """Restore every entity kind of ``payload`` in the section's order, each outcome counted in ``tally``."""
    states = _concrete_states()
    await states.restore_configuration(payload, tally, overwrite=current_import_mode() == "overwrite")
    await _import_rows("aliases", payload, tally, states.restore_aliases)
    await _import_rows("records", payload, tally, states.restore_records)


def _rolled_up(tally: dict[str, Any]) -> BackupSectionReport:
    """The typed section report of a per-entity tally."""
    errors = tally.pop("errors")
    entities = tally.values()
    created = sum(entity.get("created", 0) + entity.get("restored", 0) for entity in entities)
    updated = sum(entity.get("updated", 0) for entity in entities)
    skipped = sum(entity.get("failed", 0) for entity in entities)
    return BackupSectionReport(created=created, updated=updated, skipped=skipped, errors=errors, details=tally)


async def restored_templates() -> dict[str, StateTemplateDocument]:
    """The template documents the ``states`` restore in progress writes, by name; nothing is written.

    The importer's own decision over its payload, against the store as the import found it and the texts the
    ``storage`` restore writes before it, its programs compiled under the jq library the ``jq_library`` restore
    leaves, as the importer compiles them; ``{}`` outside an import, when it restores no ``states`` section, or when
    the importer refuses its payload whole.
    """
    from tai42_skeleton.backup.registry import restored_view

    return await restored_view(_SECTION, _templates_written) or {}


async def _templates_written(payload: Any) -> dict[str, StateTemplateDocument]:
    if not isinstance(payload, dict) or not states_store_configured():
        return {}
    try:
        read_payload_version(payload, supported=_VERSION, section=_SECTION)
    except BackupPayloadVersionError:
        return {}
    from tai42_skeleton.backup.jq_library_section import restored_library
    from tai42_skeleton.backup.storage_section import restored_texts

    restored = await restored_library()
    library = None if restored is None else restored.library
    with nullcontext() if library is None else pinned(library):
        return await _concrete_states().restored_templates(
            payload, overwrite=current_import_mode() == "overwrite", stored_with_it=frozenset(await restored_texts())
        )


def register_states_backup_section(registry: Any) -> None:
    """Register the ``states`` section on ``registry`` — called once per app construction.

    Registered among the host's core sections (never on reload), after ``jq_library``, so the documents' programs
    compile against the library its restore leaves.
    """
    registry.register_section(_SECTION, export_states, import_states, secret=False)


__all__ = ["export_states", "import_states", "register_states_backup_section", "restored_templates"]
