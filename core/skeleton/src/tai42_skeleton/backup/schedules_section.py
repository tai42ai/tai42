"""The ``schedules`` backup section: the scheduling backend's schedules, each row checked before the backend writes.

A row's ``runs_as`` pair, its contract, its state binding and its stored inputs are checked here; the accepted rows
go to the backend in one call, and the backend's own per-row refusals are mapped back to the document's rows.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    SCHEDULE_EXPORT_TOOL,
    SCHEDULE_IMPORT_TOOL,
    SCHEDULE_KIND,
    ScheduleImportError,
    ScheduleImportReport,
    ScheduleOwnership,
    ScheduleRecord,
)
from tai42_contract.backup import BackupSectionReport
from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import StatesError
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.report import section_report
from tai42_kit.model_refusals import refusals_text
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
from tai42_skeleton.schedules import check_restored_schedule_definition
from tai42_skeleton.tools.binding_save import binding_save, is_binding_refusal

if TYPE_CHECKING:
    from tai42_skeleton.backup.schedule_input_restore import ScheduleInputRestore
    from tai42_skeleton.tools.binding_save import BindingSave

_SCHEDULE_RECORDS: TypeAdapter[list[ScheduleRecord]] = TypeAdapter(list[ScheduleRecord])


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
    never its values, as is the archived ownership of a row with either, whose programs compile as its
    owner's; a stored id the records lack, an expression that does not compile and a binding the states
    store refuses are named by their own text. Any other error propagates.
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
    try:
        owner = ScheduleOwnership.model_validate(row.get("ownership")).owner
    except ValidationError as exc:
        return refusals_text(ScheduleOwnership, exc)
    name = row.get("name")
    try:
        await check_restored_schedule_definition(
            save, binding, contract, name=name if isinstance(name, str) else None, owner=owner
        )
    except ValueError as exc:
        return str(exc)
    except StatesError as exc:
        if not is_binding_refusal(exc):
            raise
        return str(exc)
    return None


async def _check_schedule_rows(
    rows: list[tuple[int, Any]], scan: RunsAsScan, save: BindingSave | None, inputs: ScheduleInputRestore
) -> tuple[list[Any], list[int], list[dict[str, Any]]]:
    """Run the ``runs_as`` write rule and key scan, the schedule definition check, then ``inputs``' check, per row.

    ``rows`` are the document's rows, each with its index there. Returns the rows to forward to the
    backend, each forwarded row's index in the document, and
    one ``{"index", "name", "error"}`` record per refused row. A ``ScheduleRecord`` row carries
    its ``runs_as`` pair, its contract and its binding under the reserved keys of its ``kwargs``;
    a row of any other shape carries none in a form the platform can read and is forwarded
    untouched for the backend to judge (it refuses a row that is not a ``ScheduleRecord`` as a
    per-row error). A refusal (a key the write rule refuses or no fire could run under, a malformed
    contract or binding, a stored id the records lack, an expression that does not compile, a binding the
    states store refuses, a target or stored input the create refuses) keeps the row from the backend; any
    other error fails the section.
    """
    forwarded: list[Any] = []
    positions: list[int] = []
    refused: list[dict[str, Any]] = []
    for index, row in rows:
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


def _names_standing(row: Any, standing: set[str]) -> bool:
    """Whether schedule ``row`` names one of the ``standing`` schedules."""
    name = row.get("name") if isinstance(row, dict) else None
    return isinstance(name, str) and name in standing


async def _import_schedules(payload: Any) -> BackupSectionReport:
    """Restore the schedules: every row checked, then the accepted rows handed to the backend in one call.

    Under skip mode a row naming a stored schedule is left out before any check: the stored one stands
    whatever the row holds. Where a row carries a binding, one binding save region is held over the
    checks and the backend's write, so what the bindings were judged against stands until they are
    stored. The mode is forwarded explicitly across the tool boundary (a backend cannot read this
    process's import-mode context); the backend validates each row as a ``ScheduleRecord``. A row
    written over a stored schedule releases the media that one held; a check or a backend write that
    raises returns every media the rows bound to pending. Once the backend has written, the report is
    kept: a claim that fails to settle leaves it standing with the rows. A document that is not a row list carries
    no binding the platform can read and is forwarded unchanged for the backend to judge.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.schedule_input_restore import ScheduleInputRestore

    mode = current_import_mode()
    stored = await _stored_schedules()
    standing = {record.name for record in stored} if mode == "skip" else set()
    document = list(enumerate(payload)) if isinstance(payload, list) else []
    rows = [(index, row) for index, row in document if not _names_standing(row, standing)]
    inputs = ScheduleInputRestore(stored)
    bound = any(_row_binding(row) is not None for _index, row in rows)
    try:
        async with binding_save(instance.app) if bound else nullcontext(None) as save:
            # One scan for the whole restore: each distinct key is read once.
            accepted, positions, refused = await _check_schedule_rows(rows, RunsAsScan(), save, inputs)
            forwarded = accepted if isinstance(payload, list) else payload
            with platform_schedule_write():
                raw = await tai42_app.tools.run_tool(SCHEDULE_IMPORT_TOOL, {"schedules": forwarded, "mode": mode})
    except BaseException:
        await inputs.abandon()
        raise
    imported = _import_report(raw)
    report = section_report(_schedules_report(imported, positions))
    report.errors = [_schedule_error_text(entry) for entry in refused] + report.errors
    report.skipped += len(refused)
    report.details["skipped_existing"] += len(document) - len(rows)
    await inputs.settle(imported)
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


def register_schedules_backup_section(registry: Any) -> None:
    """Register the ``schedules`` section on ``registry``; an unbound scheduling backend is a per-section error."""
    registry.register_section("schedules", _export_schedules, _import_schedules, secret=True)


__all__ = ["register_schedules_backup_section"]
