"""A fake scheduling backend for the schedule door tests: the contract's names and models, in memory.

It implements the protocol a real backend implements — the marker tools
(``backend_list_schedules`` / ``backend_delete_schedule``), the backup's
``backend_import_schedules``, the schedule store it registers and, in the sibling
``schedule_ext`` module, the ``schedule_task`` extension — over one in-memory store. Each
stored job carries its fired tool under :data:`TOOL_NAME_KEY`, a key that is NOT the
platform's default tool-name argument, so the platform can only learn a schedule's tool
from the ``target_name`` field the kit splits out.

``demo_report`` records every invocation, so a guard that must never reach the base tool is
proved by an empty record. ``plain_task`` has no schedule branch, so scheduling it on a
cadence raises the missing-extension error. ``list_rows_override`` makes the list tool return
whatever a test sets, so a malformed backend answer can be exercised.
"""

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    SCHEDULE_CADENCE_ADAPTER,
    ScheduleImportError,
    ScheduleImportMode,
    ScheduleImportReport,
    ScheduleListRow,
    ScheduleOwnership,
    ScheduleRecord,
    StoredSchedule,
)
from tai42_kit.backend import register_schedule_store
from tai42_kit.backend.schedule_writes import fired_kwargs, split_fired_target

if TYPE_CHECKING:
    from tai42_contract.backend import ScheduleStore
    from tai42_kit.backend import BackendDispatchSettings

#: The fake backend's own tool-name key inside a stored job's kwargs.
TOOL_NAME_KEY = "fake_target"


demo_calls: list[dict] = []
#: name -> {"args", "kwargs" (as the job fires, its target among them), "cadence" (dumped), "paused",
#: "ownership" (dumped)}
store: dict[str, dict[str, Any]] = {}
list_rows_override: list[Any] | None = None


class _Store:
    """The registered store: the entries of :data:`store` as a backend answers them."""

    async def read_all(self) -> list[StoredSchedule]:
        return [StoredSchedule.model_validate({"name": name, **entry}) for name, entry in store.items()]


def _settings() -> "BackendDispatchSettings":
    return cast("BackendDispatchSettings", SimpleNamespace(tool_name_arg=TOOL_NAME_KEY))


register_schedule_store(cast("ScheduleStore", _Store()), _settings)


@tai42_app.tools.tool
def demo_report(payload: str = "hi") -> str:
    """Record the call and echo ``payload``."""
    demo_calls.append({"payload": payload})
    return payload


@tai42_app.tools.tool
def plain_task(payload: str = "hi") -> str:
    """A tool with no schedule branch attached."""
    return payload


def _ownership_row(entry: dict) -> dict:
    """A stored entry's ownership fields as a listing row carries them."""
    return ScheduleOwnership.model_validate(entry["ownership"]).model_dump()


@tai42_app.tools.tool
def backend_list_schedules() -> list:
    """The stored schedules as ``ScheduleListRow`` dumps (no args, no kwargs)."""
    if list_rows_override is not None:
        return list_rows_override
    return [
        ScheduleListRow(
            name=name,
            target_kind="tool",
            target_name=entry["kwargs"][TOOL_NAME_KEY],
            cadence=SCHEDULE_CADENCE_ADAPTER.validate_python(entry["cadence"]),
            paused=entry["paused"],
            **_ownership_row(entry),
        ).model_dump(mode="json")
        for name, entry in store.items()
    ]


@tai42_app.tools.tool
def backend_get_schedule(name: str) -> dict:
    """A stored schedule's name and kwargs, its tool split out; ``not_found`` for a name not stored."""
    entry = store.get(name)
    if entry is None:
        return {"status": "not_found", "name": name}
    return {"name": name, "kwargs": split_fired_target(name, entry["kwargs"], TOOL_NAME_KEY)[2]}


@tai42_app.tools.tool
def backend_delete_schedule(name: str) -> dict:
    """Remove a stored schedule."""
    store.pop(name, None)
    return {"status": "deleted", "name": name}


@tai42_app.tools.tool
def backend_import_schedules(schedules: list[dict], mode: ScheduleImportMode = "skip") -> dict:
    """Store each ``ScheduleRecord`` row, the tool injected under the backend's own key."""
    created = updated = 0
    skipped_existing: list[int] = []
    errors: list[ScheduleImportError] = []
    for index, row in enumerate(schedules):
        try:
            record = ScheduleRecord.model_validate(row)
        except ValueError as exc:
            errors.append(ScheduleImportError(index=index, name=row.get("name"), error=str(exc)))
            continue
        exists = record.name in store
        if exists and mode == "skip":
            skipped_existing.append(index)
            continue
        store[record.name] = {
            "args": record.args,
            "kwargs": fired_kwargs(record, TOOL_NAME_KEY),
            "cadence": record.cadence.model_dump(mode="json"),
            "paused": record.paused,
            "ownership": record.ownership.model_dump(mode="json"),
        }
        if exists:
            updated += 1
        else:
            created += 1
    return ScheduleImportReport(
        created=created, updated=updated, skipped=0, skipped_existing=skipped_existing, errors=errors
    ).model_dump()
