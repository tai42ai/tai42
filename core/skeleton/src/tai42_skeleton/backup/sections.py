"""The host's own backup sections — the skeleton as first consumer of its ``app.backup`` facet.

Each section is a thin exporter/importer pair over the owning subsystem's existing
read/write seam; no backup logic lives in the subsystems. Exporters/importers reach
the live subsystems through ``tai42_app`` at CALL time, so a section is a closure
over the running app, not a snapshot taken at registration.

An exporter returns a JSON-safe payload; an importer returns a
:class:`BackupSectionReport`. The platform reads only its typed fields
(``created``/``updated``/``skipped``/``errors`` plus the ``fanout`` ``manifest`` and
``env`` fill with the per-worker fleet report of their reload broadcast); each
section's own counts (the ``skipped_existing`` tally, ``access_control``'s minted
``new_api_keys``) ride the open ``details`` map. A section whose backing subsystem is
absent lets the seam raise; the router catches it per-section — these functions never
swallow it. The ``manifest`` and ``env`` sections also fill ``recycle`` and ``awaiting_respawn``
with the fleet recycle roll their change ran. A change of theirs that landed but whose fleet
propagation failed is reported, not raised: its counts, its failure as the section's error, and
the fleet report and roll it still ran, so the roll is never lost to a zero-count report.
"""

from __future__ import annotations

import base64
import binascii
import logging
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Self

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError, model_validator
from pydantic_core import PydanticCustomError
from tai42_contract.app import tai42_app
from tai42_contract.app.responses import FanoutSummary, RecycleRoll
from tai42_contract.backend import (
    SCHEDULE_EXPORT_TOOL,
    SCHEDULE_IMPORT_TOOL,
    SCHEDULE_KIND,
    ScheduleImportError,
    ScheduleImportReport,
    ScheduleRecord,
)
from tai42_contract.backup import BackupSectionReport
from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import StatesError
from tai42_kit.utils.schedule_export import platform_schedule_export
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STATE_BINDING_ARG,
    platform_schedule_write,
)

from tai42_skeleton.authz.execution import IdentityAuthorityError, RunsAsScan, RunsAsWriteError
from tai42_skeleton.authz.token_free import TokenFreeConditionError
from tai42_skeleton.backup.jq_library_section import register_jq_library_backup_section
from tai42_skeleton.backup.registry import (
    BackupMode,
    _empty_report,
    current_import_mode,
    defer_to_import_end,
    restored_view,
)
from tai42_skeleton.backup.webhooks_section import _export_webhooks, _import_webhooks
from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.schedules import check_restored_schedule_definition
from tai42_skeleton.states.backup import register_states_backup_section
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
from tai42_skeleton.storage.stored_files import StoredFileClaimedError, create_stored_file, put_stored_file
from tai42_skeleton.tools.binding_save import binding_save, is_binding_refusal

if TYPE_CHECKING:
    from tai42_skeleton.backup.schedule_input_restore import ScheduleInputRestore
    from tai42_skeleton.config.service import ApplyResult
    from tai42_skeleton.operations._broadcast import FleetBroadcastError
    from tai42_skeleton.tools.binding_save import BindingSave

logger = logging.getLogger(__name__)

_SCHEDULE_RECORDS: TypeAdapter[list[ScheduleRecord]] = TypeAdapter(list[ScheduleRecord])


# -- manifest ----------------------------------------------------------------


def _export_manifest() -> dict[str, Any]:
    # Preserved-tag view: each ``!ENV`` reference travels as its literal marker
    # string, not the resolved secret, so this non-secret section carries no live secret.
    return tai42_app.config.config_manager.read_manifest_preserved()


async def _import_manifest(payload: dict[str, Any]) -> BackupSectionReport:
    # Import cycle: config.service -> results -> _broadcast -> app.instance -> app.server -> serving_core -> here.
    from tai42_skeleton.config.service import ConfigService
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    # Replaces the persisted manifest as a whole through the pipeline (validate on the
    # resolved projection, persist, reload, broadcast). Validation failure raises here
    # with nothing persisted; the router records it as this section's error.
    try:
        result = await ConfigService.from_app().apply_replace(payload)
    except FleetBroadcastError as exc:
        return _landed_change_report("manifest", exc, updated=1)
    return _applied_change_report(result, updated=1)


# -- env ---------------------------------------------------------------------


def _export_env() -> dict[str, str]:
    try:
        return tai42_app.config.config_manager.read_env()
    except FileNotFoundError:
        # No env file yet is a normal empty state, not an error.
        return {}


async def _import_env(payload: dict[str, str]) -> BackupSectionReport:
    from tai42_skeleton.config.service import ConfigService
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    config_manager = tai42_app.config.config_manager
    try:
        existing = config_manager.read_env()
    except FileNotFoundError:
        existing = {}
    created = sum(1 for key in payload if key not in existing)
    updated = sum(1 for key in payload if key in existing)
    # Apply through the pipeline: validated, reloaded, broadcast to the fleet.
    try:
        result = await ConfigService.from_app().apply_env_change(payload)
    except FleetBroadcastError as exc:
        return _landed_change_report("env", exc, created=created, updated=updated)
    return _applied_change_report(result, created=created, updated=updated)


# -- the config sections' reports ---------------------------------------------


def _applied_change_report(result: ApplyResult, *, created: int = 0, updated: int = 0) -> BackupSectionReport:
    """The report of a config section whose change applied: its counts, fan-out, roll and span release."""
    from tai42_skeleton.operations._broadcast import result_recycle_roll

    roll = result_recycle_roll(result)
    return BackupSectionReport(
        created=created,
        updated=updated,
        fanout=FanoutSummary.model_validate(result.fanout),
        recycle=None if roll is None else RecycleRoll.model_validate(roll),
        awaiting_respawn=list(result.awaiting_respawn),
        roll_deferred=result.roll_deferred,
        roll_deferred_to=result.roll_deferred_to,
        span_release_error=result.span_release_error,
    )


def _landed_change_report(
    section: str, exc: FleetBroadcastError, *, created: int = 0, updated: int = 0
) -> BackupSectionReport:
    """The report of a config section whose change landed but whose propagation failed (``exc``).

    The change is persisted, so its counts stand; the failure is the section's error (WARNING-logged
    with its traceback), next to the fleet report, the recycle roll the change still ran and the
    workers awaiting a respawn after it, and the span release.
    """
    from tai42_skeleton.operations._broadcast import fleet_fanout, roll_outcome_body

    logger.warning("backup import of section %r: %s", section, exc, exc_info=exc)
    return BackupSectionReport(
        created=created,
        updated=updated,
        errors=[str(exc)],
        fanout=FanoutSummary.model_validate(fleet_fanout(exc.report)),
        **roll_outcome_body(exc.roll),
        span_release_error=exc.span_release_error,
    )


# -- access_control ----------------------------------------------------------


async def _export_access_control() -> dict[str, Any]:
    from tai42_skeleton.access_control.backup import export_access_control

    return await export_access_control()


async def _import_access_control(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.access_control.backup import import_access_control

    return await import_access_control(payload, current_import_mode())


# -- sub_mcp -----------------------------------------------------------------


async def _export_sub_mcp() -> dict[str, Any]:
    # From the durable store (source of truth), not this worker's in-process cache.
    from tai42_skeleton.sub_mcp.store import get_sub_mcp_store

    routes = await get_sub_mcp_store().list_routes()
    return {slug: config.model_dump() for slug, config in routes.items()}


async def _import_sub_mcp(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.sub_mcp import service
    from tai42_skeleton.sub_mcp.store import get_sub_mcp_store

    store = get_sub_mcp_store()
    mode = current_import_mode()
    report = _empty_report()
    for slug, config in payload.items():
        # Counts reflect DURABLE state (store presence), not this worker's local cache.
        existed = await store.get_route(slug) is not None
        if existed and mode == "skip":
            # Existing route (keyed by slug) left untouched — stored config and local binding intact.
            report.details["skipped_existing"] += 1
            continue
        if not isinstance(config, dict) or "tools" not in config:
            # Malformed entry is a loud per-slug rejection, never an aborted restore.
            report.errors.append(
                f"sub-MCP app {slug!r}: malformed backup entry (expected a mapping with a 'tools' key)"
            )
            report.skipped += 1
            continue
        try:
            # The service validates slug shape + transport BEFORE its store write, so a
            # malformed slug is a per-slug rejection, never a phantom route or garbage row.
            await service.register_sub_mcp_app(slug, config["tools"], config.get("transport", "http"))
        except ValueError as exc:
            report.errors.append(f"sub-MCP app {slug!r}: {exc}")
            report.skipped += 1
            continue
        if existed:
            report.updated += 1
        else:
            report.created += 1
    return report


# -- conversations -----------------------------------------------------------


async def _export_conversations() -> dict[str, Any]:
    from tai42_skeleton.conversations.backup import export_conversation_routes

    return await export_conversation_routes()


async def _import_conversations(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.conversations.backup import import_conversation_routes

    return await import_conversation_routes(payload, current_import_mode())


# -- conversation target config ----------------------------------------------


async def _export_conversation_target_config() -> dict[str, Any]:
    from tai42_skeleton.conversations.target_config_backup import export_target_configs

    return await export_target_configs()


async def _import_conversation_target_config(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.conversations.target_config_backup import import_target_configs

    return await import_target_configs(payload, current_import_mode())


# -- storage -----------------------------------------------------------------


class _StoredObjectEntry(BaseModel):
    """One stored file in the ``storage`` section: its bytes as UTF-8 text or base64, its content type, its record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content_text: str | None = None
    content_base64: str | None = None
    content_type: str | None = None
    ownership: StoredFileOwnership

    @model_validator(mode="before")
    @classmethod
    def _an_object(cls, value: object) -> object:
        if not isinstance(value, dict):
            raise PydanticCustomError("entry_type", "entry must be an object carrying content_text or content_base64")
        return value

    @model_validator(mode="after")
    def _exactly_one_content(self) -> Self:
        if (self.content_text is None) == (self.content_base64 is None):
            raise PydanticCustomError(
                "content_one_of", "entry must carry exactly one of content_text or content_base64"
            )
        return self


def _stored_object_entry(data: bytes, content_type: str | None, ownership: StoredFileOwnership) -> dict[str, Any]:
    # Strict UTF-8 is the store's own definition of text; the decode is lossless, so
    # ``content_text`` reproduces the bytes exactly.
    owned = {"content_type": content_type, "ownership": ownership.model_dump(mode="json")}
    try:
        return {"content_text": data.decode("utf-8"), **owned}
    except UnicodeDecodeError:
        return {"content_base64": base64.b64encode(data).decode("ascii"), **owned}


async def _export_storage() -> dict[str, dict[str, Any]]:
    """Every stored file, by its record, with its object read from the provider: the platform's dump, no reach asked."""
    provider = tai42_app.storage.resource_manager.provider
    payload: dict[str, dict[str, Any]] = {}
    for path, ownership in await stored_file_ownership().read_all():
        try:
            stored = await provider.load_object(path)
        except FileNotFoundError as exc:
            raise RuntimeError(f"stored file {path!r} has an ownership record but no object in the store") from exc
        payload[path] = _stored_object_entry(stored.data, stored.content_type, ownership)
    return payload


def _reject_template(report: BackupSectionReport, path: str, reason: object) -> None:
    # A per-path rejection is recorded loudly and the rest of the section still restores.
    report.errors.append(f"template {path!r}: {reason}")
    report.skipped += 1
    logger.warning("backup restore skipped template path %r: %s", path, reason)


class _StorageRowRefusedError(Exception):
    """A backup row the restore does not write, with the reason."""


def _storage_row_content(path: str, raw_entry: Any) -> tuple[bytes, _StoredObjectEntry]:
    """The bytes and the entry a backup row restores.

    A row the restore refuses raises :class:`_StorageRowRefusedError`.
    """
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path

    try:
        # An untrusted backup can carry a traversal key writing outside the store
        # root; guard each key BEFORE the write.
        safe_template_path(path)
    except UnsafeTemplatePathError as exc:
        raise _StorageRowRefusedError(str(exc)) from exc
    try:
        entry = _StoredObjectEntry.model_validate(raw_entry)
    except ValidationError as exc:
        raise _StorageRowRefusedError(refusals_text(_StoredObjectEntry, exc)) from exc
    if entry.content_text is not None:
        return entry.content_text.encode("utf-8"), entry
    try:
        return base64.b64decode(entry.content_base64 or "", validate=True), entry
    except binascii.Error as exc:
        raise _StorageRowRefusedError(f"content_base64 is not valid base64 ({exc})") from exc


def _accepted_storage_row(
    report: BackupSectionReport, path: str, raw_entry: Any
) -> tuple[bytes, _StoredObjectEntry] | None:
    """The bytes and the entry a backup row restores, or ``None`` after recording its refusal."""
    try:
        return _storage_row_content(path, raw_entry)
    except _StorageRowRefusedError as refused:
        _reject_template(report, path, refused)
        return None


_STORAGE: Final = "storage"

_StorageRow = tuple[str, bytes, _StoredObjectEntry]


async def _restore_storage_row(
    report: BackupSectionReport, mode: BackupMode, path: str, data: bytes, entry: _StoredObjectEntry
) -> None:
    """Restore one row as a stored file, its record claimed or held through its object's write, counted in ``report``.

    A key with no record is the stored file's create, refused where an object that is no stored
    file holds it; an existing stored file is left untouched in skip mode and, outside it, takes
    the backup's object, then its record, while its record is held, so a row refused at its
    object write, or by a configuration holding the file, changes nothing.
    A key on or under a platform place is refused, as is a key or content the provider refuses, and
    content a stored object that uses the text refuses.
    """
    from tai42_contract.storage import StoragePathConflictError

    from tai42_skeleton.template.errors import StoredTextRefusedError

    resource_manager = tai42_app.storage.resource_manager

    async def _write_object() -> None:
        await resource_manager.upload_bytes(path, data, entry.content_type)

    async def _remove_object() -> None:
        await resource_manager.delete_object(path, standing=nullcontext())

    try:
        if mode == "skip":
            await create_stored_file(path, entry.ownership, _write_object, _remove_object, standing=nullcontext())
            replaced = False
        else:
            replaced = await put_stored_file(path, entry.ownership, _write_object, _remove_object)
    except StoredFileClaimedError:
        # Skip mode: an existing stored file is left untouched.
        report.details["skipped_existing"] += 1
        return
    except (BadRequestError, ConflictError) as exc:
        # A key on or under a platform place, a key or content the provider refuses, a key
        # held by an object that is no stored file, or a file a configuration holds.
        _reject_template(report, path, exc)
        return
    except StoragePathConflictError as exc:
        # A key colliding with stored objects: a directory still holding objects, or a file above it.
        _reject_template(report, path, exc)
        return
    except StoredTextRefusedError as exc:
        # A stored object that uses the text refuses this content for it.
        _reject_template(report, path, exc)
        return
    if replaced:
        report.updated += 1
    else:
        report.created += 1


async def _lowering_rows(rows: list[_StorageRow]) -> set[str]:
    """The paths of ``rows`` that would leave an existing stored file shared with ``*`` not shared with it."""
    if not rows:
        return set()
    records = await stored_file_ownership().get_many([path for path, _data, _entry in rows])
    return {
        path
        for path, _data, entry in rows
        if (record := records.get(path)) is not None
        and record.shared_with_everyone
        and not entry.ownership.shared_with_everyone
    }


async def _restore_lowering_rows(rows: list[_StorageRow], report: BackupSectionReport) -> None:
    for path, data, entry in rows:
        await _restore_storage_row(report, "overwrite", path, data, entry)


async def _import_storage(payload: dict[str, Any]) -> BackupSectionReport:
    """Restore each row as a stored file (:func:`_restore_storage_row`); a row lowering a file's sharing at the end.

    Outside skip mode, a row that would leave an existing stored file shared with ``*`` not shared
    with it is deferred to the import's end, so it is decided against the configurations the
    restore leaves standing; every other row is restored here, before the sections that name
    stored files.
    """
    mode = current_import_mode()
    report = _empty_report()
    rows: list[_StorageRow] = []
    for path, raw_entry in payload.items():
        accepted = _accepted_storage_row(report, path, raw_entry)
        if accepted is not None:
            rows.append((path, *accepted))
    lowering = set() if mode == "skip" else await _lowering_rows(rows)
    for path, data, entry in rows:
        if path not in lowering:
            await _restore_storage_row(report, mode, path, data, entry)
    deferred = [row for row in rows if row[0] in lowering]
    if deferred:
        defer_to_import_end(_STORAGE, partial(_restore_lowering_rows, deferred))
    return report


async def restored_texts() -> dict[str, str]:
    """The UTF-8 texts the storage restore in progress writes, by path; ``{}`` outside one.

    Under ``skip`` a path that is a stored file when the restore began is left out: the restore keeps
    the stored file there.
    """
    return await restored_view(_STORAGE, _texts_written) or {}


async def _texts_written(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    rows: dict[str, bytes] = {}
    for path, raw_entry in payload.items():
        try:
            rows[path] = _storage_row_content(path, raw_entry)[0]
        except _StorageRowRefusedError:
            continue  # Never written: the stored object stays.
    if current_import_mode() == "skip":
        for path in await stored_file_ownership().get_many(list(rows)):
            del rows[path]
    texts: dict[str, str] = {}
    for path, data in rows.items():
        try:
            texts[path] = data.decode("utf-8")
        except UnicodeDecodeError:
            # Not text: its own write is refused by every template that reads it, so judging
            # against what is stored there now reaches the same answer.
            continue
    return texts


# -- schedules ---------------------------------------------------------------


async def _stored_schedules() -> list[ScheduleRecord]:
    """The backend's export validated as ``list[ScheduleRecord]``.

    An unbound backend has no export tool, so ``run_tool`` raises the unknown-tool error and the
    router records it per-section; an export of another shape raises loudly the same way.
    """
    with platform_schedule_export():
        raw = await tai42_app.tools.run_tool(SCHEDULE_EXPORT_TOOL, {})
    return _SCHEDULE_RECORDS.validate_python(raw)


async def _export_schedules() -> list[dict[str, Any]]:
    """The stored schedules (:func:`_stored_schedules`), dumped."""
    return [record.model_dump(mode="json") for record in await _stored_schedules()]


async def _schedule_definition_refusal(
    row: dict[str, Any], kwargs: dict[str, Any], save: BindingSave | None
) -> str | None:
    """Why the state binding and contract a schedule ``row``'s ``kwargs`` carry are refused, or ``None``.

    ``save`` is the restore's open binding save region, ``None`` exactly when no row carries a
    binding. A binding or contract that breaks its model is named by its field paths and rules,
    never its values; a stored id the records lack and a binding the states store refuses are
    named by their own text. Any other error propagates.
    """
    raw = _row_binding(row)
    raw_contract = kwargs.get(SCHEDULE_CONTRACT_ARG)
    if raw is None and raw_contract is None:
        return None
    try:
        binding = StateBinding.model_validate(raw) if raw is not None else None
    except ValidationError as exc:
        return refusals_text(StateBinding, exc)
    try:
        contract = ParkableDoorMixin.model_validate(raw_contract) if raw_contract is not None else None
    except ValidationError as exc:
        return refusals_text(ParkableDoorMixin, exc)
    name = row.get("name")
    try:
        await check_restored_schedule_definition(save, binding, contract, name=name if isinstance(name, str) else None)
    except ValueError as exc:
        return str(exc)
    except StatesError as exc:
        if not is_binding_refusal(exc):
            raise
        return str(exc)
    return None


async def _check_schedule_rows(
    payload: Any, scan: RunsAsScan, save: BindingSave | None, inputs: ScheduleInputRestore
) -> tuple[Any, list[int], list[dict[str, Any]]]:
    """Run the ``runs_as`` write rule and key scan, the schedule definition check, then ``inputs``' check, per row.

    Returns the rows to forward to the backend, each forwarded row's index in ``payload``, and
    one ``{"index", "name", "error"}`` record per refused row. A ``ScheduleRecord`` row carries
    its ``runs_as`` pair, its contract and its binding under the reserved keys of its ``kwargs``;
    a row of any other shape carries none in a form the platform can read and is forwarded
    untouched for the backend to judge (it refuses a row that is not a ``ScheduleRecord`` as a
    per-row error). A refusal (a key the write rule refuses or no fire could run under, a malformed
    contract or binding, a stored id the records lack, a binding the states store refuses, a target or
    stored input the create refuses) keeps the row from the backend; any other error fails the section.
    """
    if not isinstance(payload, list):
        return payload, [], []
    forwarded: list[Any] = []
    positions: list[int] = []
    refused: list[dict[str, Any]] = []
    for index, row in enumerate(payload):
        kwargs = row.get("kwargs") if isinstance(row, dict) else None
        if isinstance(kwargs, dict):
            try:
                await scan.assert_usable(
                    SCHEDULE_KIND.noun.one,
                    kwargs.get(SCHEDULE_RUNS_AS_ARG),
                    bound_fingerprint=kwargs.get(SCHEDULE_RUNS_AS_FINGERPRINT_ARG),
                )
            except (RunsAsWriteError, IdentityAuthorityError, TokenFreeConditionError) as exc:
                refused.append({"index": index, "name": row.get("name"), "error": str(exc)})
                continue
        refusal = await _schedule_definition_refusal(row, kwargs, save) if isinstance(kwargs, dict) else None
        if refusal is None:
            refusal = await inputs.admit(row)
        if refusal is not None:
            refused.append({"index": index, "name": row.get("name"), "error": refusal})
            continue
        forwarded.append(row)
        positions.append(index)
    return forwarded, positions, refused


def _row_binding(row: Any) -> Any:
    """The raw door binding a schedule row carries under its ``kwargs``, or ``None``."""
    kwargs = row.get("kwargs") if isinstance(row, dict) else None
    return kwargs.get(SCHEDULE_STATE_BINDING_ARG) if isinstance(kwargs, dict) else None


async def _import_schedules(payload: Any) -> BackupSectionReport:
    """Restore the schedules: every row checked, then the accepted rows handed to the backend in one call.

    Where a row carries a binding, one binding save region is held over the checks and the
    backend's write, so what the bindings were judged against stands until they are stored. The
    mode is forwarded explicitly across the tool boundary (a backend cannot read this process's
    import-mode context); the backend validates each row as a ``ScheduleRecord``. Outside skip mode
    the stored schedules are read first, a row written over one releasing the media it held; a check
    or a backend write that raises returns every media the rows bound to pending.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.schedule_input_restore import ScheduleInputRestore

    mode = current_import_mode()
    inputs = ScheduleInputRestore([] if mode == "skip" else await _stored_schedules())
    bound = isinstance(payload, list) and any(_row_binding(row) is not None for row in payload)
    try:
        async with binding_save(instance.app) if bound else nullcontext(None) as save:
            # One scan for the whole restore: each distinct key is read once.
            forwarded, positions, refused = await _check_schedule_rows(payload, RunsAsScan(), save, inputs)
            with platform_schedule_write():
                raw = await tai42_app.tools.run_tool(SCHEDULE_IMPORT_TOOL, {"schedules": forwarded, "mode": mode})
    except BaseException:
        await inputs.abandon()
        raise
    imported = _import_report(raw)
    await inputs.settle(imported)
    report = _schedules_report(imported, positions)
    report.errors = [_schedule_error_text(entry) for entry in refused] + report.errors
    report.skipped += len(refused)
    return report


def _import_report(raw: Any) -> ScheduleImportReport:
    """The scheduling backend's import result, which must be a ``ScheduleImportReport``.

    Any other shape raises ``TypeError`` naming the violation, so the section errors loudly rather
    than mis-reporting a restore.
    """
    try:
        return ScheduleImportReport.model_validate(raw)
    except ValidationError as exc:
        raise TypeError(
            f"the scheduling backend's {SCHEDULE_IMPORT_TOOL} returned a report that is not ScheduleImportReport: {exc}"
        ) from exc


def _schedules_report(report: ScheduleImportReport, positions: list[int]) -> BackupSectionReport:
    """Map the scheduling backend's import report into the typed section report.

    Its counts fill the typed fields, its per-row errors (each rendered as a string) fill
    ``errors``, and the count of its ``skipped_existing`` rows rides ``details``. ``positions``
    maps the backend's row index (over the rows it was handed) back to the row's index in the
    restored document.
    """
    return BackupSectionReport(
        created=report.created,
        updated=report.updated,
        skipped=report.skipped,
        errors=[_schedule_error_text(_document_row(entry, positions)) for entry in report.errors],
        details={"skipped_existing": len(report.skipped_existing)},
    )


def _document_row(entry: ScheduleImportError, positions: list[int]) -> dict[str, Any]:
    """A backend error record re-indexed from the backend's row to the document's row.

    An out-of-range ``index`` is kept as the backend reported it.
    """
    row = entry.model_dump()
    if 0 <= entry.index < len(positions):
        row["index"] = positions[entry.index]
    return row


def _schedule_error_text(entry: dict[str, Any]) -> str:
    """Render one ``{"index", "name", "error"}`` error record as a string for the typed report."""
    return f"schedule {entry['name']!r} (row {entry['index']}): {entry['error']}"


# -- connector_categories / connector_connections / connector_oauth_clients ----


async def _export_connector_categories() -> dict[str, Any]:
    from tai42_skeleton.connectors.store.backup import export_connector_categories

    return await export_connector_categories()


async def _import_connector_categories(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_categories

    return await import_connector_categories(payload, current_import_mode())


async def _export_connector_connections() -> list[dict[str, Any]]:
    from tai42_skeleton.connectors.store.backup import export_connector_connections

    return await export_connector_connections()


async def _import_connector_connections(payload: list[dict[str, Any]]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_connections

    return await import_connector_connections(payload, current_import_mode())


async def _export_connector_oauth_clients() -> list[dict[str, Any]]:
    from tai42_skeleton.connectors.store.backup import export_connector_oauth_clients

    return await export_connector_oauth_clients()


async def _import_connector_oauth_clients(payload: list[dict[str, Any]]) -> BackupSectionReport:
    from tai42_skeleton.connectors.store.backup import import_connector_oauth_clients

    return await import_connector_oauth_clients(payload, current_import_mode())


# -- versioned_documents (the kind-agnostic versioned-document store) ---------


async def _export_versioned_documents() -> dict[str, Any]:
    from tai42_skeleton.versioning.backup import export_versioned_documents

    return await export_versioned_documents()


async def _import_versioned_documents(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.versioning.backup import import_versioned_documents

    return await import_versioned_documents(payload, current_import_mode())


# -- tool_meta (the folder tree + per-tool organizational overlay) ------------


async def _export_tool_meta() -> dict[str, Any]:
    from tai42_skeleton.tool_meta.backup import export_tool_meta

    return await export_tool_meta()


async def _import_tool_meta(payload: dict[str, Any]) -> BackupSectionReport:
    from tai42_skeleton.tool_meta.backup import import_tool_meta

    return await import_tool_meta(payload, current_import_mode())


# -- registration ------------------------------------------------------------


def register_core_sections(registry: Any) -> None:
    """Register the skeleton's built-in sections on ``registry``.

    Called once per app-object construction, so an in-place reload (same app object)
    never re-registers. Registration order IS an import's replay order: a section
    deciding its records against live state another section restores is registered AFTER it.
    """
    registry.register_section("manifest", _export_manifest, _import_manifest)
    # Before every section whose records name a stored resource by id (the env's settings,
    # access control, states, webhooks, conversations, schedules): they are checked against
    # the objects this section restores. Its rows lowering a file's sharing run at the import's
    # end, against the configurations those sections leave.
    registry.register_section(_STORAGE, _export_storage, _import_storage)
    registry.register_section("env", _export_env, _import_env, secret=True)
    # The jq library's files, one checked write: after ``storage``, before ``states``, whose templates' programs call
    # the library's defs.
    register_jq_library_backup_section(registry)
    registry.register_section("access_control", _export_access_control, _import_access_control, secret=True)
    registry.register_section("sub_mcp", _export_sub_mcp, _import_sub_mcp)
    # States before every section that restores a binding: a restored binding attaches templates
    # on states, so the declarations and stored templates it names restore first.
    register_states_backup_section(registry)
    # AFTER ``access_control`` and ``storage`` (records decided against the live policy
    # store, which those restore). secret=True: the bulk export aggregates hook
    # ``tool_kwargs`` and full token hashes, broader than the grantable per-record read.
    registry.register_section("webhooks", _export_webhooks, _import_webhooks, secret=True)
    # AFTER ``access_control``/``storage``, as ``webhooks``. secret=False: export equals the
    # grantable route-list read (``callback_secret`` excluded, re-minted only on overwrite).
    registry.register_section("conversations", _export_conversations, _import_conversations)
    # The per-target conversation config (multichannel opt-in + first-contact greeting).
    # Non-secret operator config — the connectors split's non-secret half — registered
    # beside the routing rows it configures.
    registry.register_section(
        "conversation_target_config",
        _export_conversation_target_config,
        _import_conversation_target_config,
    )
    # Unconditional: an unbound scheduling backend surfaces as a per-section error, not a gap.
    registry.register_section("schedules", _export_schedules, _import_schedules, secret=True)
    registry.register_section("connector_categories", _export_connector_categories, _import_connector_categories)
    registry.register_section(
        "connector_connections", _export_connector_connections, _import_connector_connections, secret=True
    )
    registry.register_section(
        "connector_oauth_clients", _export_connector_oauth_clients, _import_connector_oauth_clients, secret=True
    )
    # Body-opaque and kind-agnostic, so ONE section covers every kind. secret=True:
    # the ``settings_profile`` kind stores env values verbatim, secrets included
    # (``SettingsProfileBody.env``), so the section is secret-bearing.
    registry.register_section(
        "versioned_documents", _export_versioned_documents, _import_versioned_documents, secret=True
    )
    # Tool-metadata overlay (folders + per-tool rows). Not secret-bearing.
    registry.register_section("tool_meta", _export_tool_meta, _import_tool_meta)
