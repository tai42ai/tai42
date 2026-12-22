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
enters; every row it does not reach lands. Under ``skip`` a stored row of any kind is left
untouched and counted in its ``skipped_existing``. Order is load-bearing: the configuration
rows → aliases → records (a record needs its declared state).

FEATURE GATE: with the ``states`` component's database unbound the exporter answers an
EMPTY payload and the importer refuses loudly (restoring into a feature that cannot serve
it would silently strand it).
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.states.models import StateTemplateDocument, WriteOrigin
from tai42_kit.backup.payload import BackupPayloadVersionError, read_payload_version
from tai42_kit.utils.data.jq_library import pinned

from tai42_skeleton.states.db import states_store_configured
from tai42_skeleton.states.store import PostgresStatesStore

_SECTION = "states"
_VERSION = 2

# What a malformed or service-refused entity raises: the state store's own error family,
# plus the shape errors a hand-edited payload produces. Never a bare ``Exception``.
_ENTITY_ERRORS = (StatesError, KeyError, TypeError, ValueError)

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
    templates = [row["body"] for row in await store.list_templates()]
    declarations: list[dict[str, Any]] = []
    attachments: list[dict[str, Any]] = []
    aliases: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    from tai42_skeleton.app import instance

    for decl in await store.list_declarations():
        state = decl["name"]
        # A backup must not capture records that silently lack a held save.
        await instance.app.states.drain_pending_saves(state, held="raise", scan="backup export")
        declarations.append(
            {
                "name": state,
                "description": decl.get("description") or "",
                "schema": decl["schema"],
                "subject_kinds": list(decl["subject_kinds"]),
                "default_subject_kind": decl["default_subject_kind"],
                "retention_days": decl.get("retention_days"),
                "effective_schema": decl["effective_schema"],
            }
        )
        attachments.extend(
            {
                "state": state,
                "template": attachment["template"],
                "path": list(attachment["path"]),
                "parameters": dict(attachment["parameters"] or {}),
                "declarations": dict(attachment["declarations"] or {}),
            }
            for attachment in await store.list_attachments_for_state(state)
        )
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


async def _import_aliases(payload: dict[str, Any], report: dict[str, Any]) -> None:
    # ``restore_aliases`` is the states section's own restore path (off the ``AppStates``
    # protocol), reached through the concrete skeleton facet.
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.registry import current_import_mode

    overwrite = current_import_mode() == "overwrite"
    aliases_by_state: dict[str, list[dict[str, Any]]] = {}
    for entry in payload.get("aliases") or []:
        aliases_by_state.setdefault(entry["state"], []).append({k: v for k, v in entry.items() if k != "state"})
    for state, rows in aliases_by_state.items():
        try:
            skipped = await instance.app.states.restore_aliases(
                state, rows, origin=_RESTORE_ORIGIN, overwrite=overwrite
            )
        except _ENTITY_ERRORS as exc:
            report["aliases"]["failed"] += len(rows)
            report["errors"].append(f"aliases for state {state!r}: {exc}")
            continue
        report["aliases"]["skipped_existing"] += skipped
        report["aliases"]["restored"] += len(rows) - skipped


async def _import_records(payload: dict[str, Any], report: dict[str, Any]) -> None:
    # ``restore_records`` is the states section's own restore path (off the ``AppStates``
    # protocol), reached through the concrete skeleton facet.
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.registry import current_import_mode

    overwrite = current_import_mode() == "overwrite"
    records_by_state: dict[str, list[dict[str, Any]]] = {}
    for entry in payload.get("records") or []:
        records_by_state.setdefault(entry["state"], []).append({k: v for k, v in entry.items() if k != "state"})
    for state, rows in records_by_state.items():
        try:
            skipped = await instance.app.states.restore_records(
                state, rows, origin=_RESTORE_ORIGIN, overwrite=overwrite
            )
        except _ENTITY_ERRORS as exc:
            report["records"]["failed"] += len(rows)
            report["errors"].append(f"records for state {state!r}: {exc}")
            continue
        report["records"]["skipped_existing"] += skipped
        report["records"]["restored"] += len(rows) - skipped


async def import_states(payload: dict[str, Any]) -> BackupSectionReport:
    """The section importer: the configuration rows as the backup holds them, then aliases, then records.

    Rolls the per-entity outcomes into the typed section report: ``created`` sums each
    entity kind's newly-made rows (and the bulk-restored aliases/records), ``updated`` the
    replaced rows, ``skipped`` the per-entity REJECTIONS (each also in ``errors``). The
    full per-entity breakdown rides ``details``, a stored entity of any kind left untouched
    under ``skip`` in its ``skipped_existing``. A payload of any other version is refused.
    """
    read_payload_version(payload, supported=_VERSION, section=_SECTION)
    if not states_store_configured():
        raise RuntimeError(
            "cannot import the states section: bind the 'states' component's database to enable the feature"
        )
    from tai42_skeleton.backup.registry import current_import_mode

    tally = _new_import_report()
    await _concrete_states().restore_configuration(payload, tally, overwrite=current_import_mode() == "overwrite")
    await _import_aliases(payload, tally)
    await _import_records(payload, tally)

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
    from tai42_skeleton.backup.registry import current_import_mode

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
