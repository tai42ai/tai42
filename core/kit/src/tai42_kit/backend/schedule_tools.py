"""The schedule tools every scheduling backend offers, built once over its schedule store.

:func:`register_schedule_tools` registers them over a backend's
:class:`~tai42_contract.backend.schedule_store.ScheduleStore`: list, get, update, pause, resume,
run now, exists, delete, share, unshare, the write of a schedule at a session or an agent, and the export/import
pair, and registers the schedule's
owned kind over the same store. Each tool has one argument list and one reply on every backend; a
status reply is ``{"status": ..., "name": name}``. What a store cannot represent is refused here,
before any write: a name it cannot hold, a cadence its scheduler cannot fire, a next run that
is no date, a paused schedule on a store that holds none.

Every tool that names a schedule asks the one ownership check of it: the list answers the
caller's reach, a get is a read, run now a use, and every write — update, pause, resume, delete,
share, unshare — the owner's, decided and made under the schedule's lock. A schedule the caller
does not reach answers as one that is not stored. The import writes the records the platform door that
entered it decided (the backup restore), as they are given, and is refused outside one; the export
answers every stored schedule to the platform's own export alone.
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from tai42_contract.app import tai42_app
from tai42_contract.backend.schedule_store import ScheduleStore, StoredSchedule
from tai42_contract.backend.scheduling import (
    SCHEDULE_CADENCE_ADAPTER,
    SCHEDULE_KIND,
    OwnedSchedule,
    ScheduleDetail,
    ScheduleImportError,
    ScheduleImportMode,
    ScheduleImportReport,
    ScheduleListRow,
    ScheduleRecord,
)
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.ownership import (
    LockRecords,
    OwnedKindRegistration,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
    RemovedRecords,
    sharing_act,
)
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SESSION_KIND

from tai42_kit.backend.job_arguments import job_arguments
from tai42_kit.backend.schedule_writes import (
    check_cadence_supported,
    check_name_supported,
    check_next_run_supported,
    owned_schedule,
    written_ownership,
)
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.tool_surface import UnsupportedBackendTool, backend_tool
from tai42_kit.backend.worker_fire import record_fire_error, register_schedule_fire_store
from tai42_kit.ownership import held_name_gone, records_to_remove, whole_store_registration
from tai42_kit.utils.runtime.schedule_util import normalize_schedule
from tai42_kit.utils.schedule_export import assert_platform_schedule_export
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
    assert_platform_schedule_write,
    pop_schedule_input,
    pop_schedule_target_kind,
)

#: The message of an update given no change.
NO_CHANGES = "No changes provided; nothing updated."


def split_fired_target(
    name: str, kwargs: dict[str, Any], tool_name_arg: str
) -> tuple[ConversationTargetKind, str, dict[str, Any]]:
    """The fired target's kind and name, and the record's own kwargs, of a stored schedule's job kwargs.

    The kwargs the writer derives from the record (:func:`~tai42_kit.backend.schedule_writes.fired_kwargs`: the
    target and the schedule door's signal) are left out of the rest. ``kwargs`` is left untouched. A schedule
    without its target in its kwargs was not created through the backend's schedule door, and raises ``ValueError``.
    """
    rest = dict(kwargs)
    target_name = rest.pop(tool_name_arg, None)
    rest.pop(SCHEDULE_DOOR_ARG, None)
    try:
        target_kind = pop_schedule_target_kind(rest)
    except TypeError as exc:
        raise ValueError(f"schedule {name!r} carries a malformed target kind: {exc}") from exc
    if target_name is None or target_kind is None:
        raise ValueError(
            f"schedule {name!r} carries no {tool_name_arg!r} or no {SCHEDULE_TARGET_KIND_ARG!r}; "
            "it was not created through this backend's schedule door"
        )
    return target_kind, target_name, rest


def paused_import_refusal(name: str, label: str) -> str:
    """The import error of a paused record on a store that holds no paused schedule."""
    return (
        f"schedule {name!r} has paused=True; the {label} backend has no paused-schedule "
        "representation, so it was not created as an active schedule"
    )


def register_schedule_tools(  # noqa: C901, PLR0915 - one closure per tool
    store: ScheduleStore,
    settings: Callable[[], BackendDispatchSettings],
    label: str,
    module: str,
) -> None:
    """Register the thirteen schedule tools of one backend over ``store``, and the schedule kind over it.

    ``settings`` is the backend's settings accessor, read at each call for the tool-name argument
    the stored job kwargs carry the fired tool under. ``label`` is the backend's name, as a
    refusal names it. ``module`` is the backend package the tools are registered as tools of
    (:func:`~tai42_kit.backend.tool_surface.backend_tool`). ``store`` is also where the worker
    records a schedule's failed fire (:func:`~tai42_kit.backend.worker_fire.register_schedule_fire_store`),
    so the listing reads the row error the fire writes.
    """
    register_schedule_fire_store(store)
    tai42_app.ownership.register(schedule_registration(store, settings))
    tool = backend_tool(module)

    def status(state: str, name: str) -> dict[str, Any]:
        return {"status": state, "name": name}

    def listing_row(stored: StoredSchedule) -> ScheduleListRow:
        target_kind, target_name, _ = split_fired_target(stored.name, stored.kwargs, settings().tool_name_arg)
        ownership = stored.ownership
        return ScheduleListRow(
            name=stored.name,
            target_kind=target_kind,
            target_name=target_name,
            cadence=stored.cadence,
            paused=stored.paused,
            enabled=ownership.enabled,
            owner=ownership.owner,
            visibility=ownership.visibility,
            shared_with=ownership.shared_with,
            runs_as=stored.kwargs.get(SCHEDULE_RUNS_AS_ARG),
            runs_as_fingerprint=stored.kwargs.get(SCHEDULE_RUNS_AS_FINGERPRINT_ARG),
            transferred_by=ownership.transferred_by,
            transferred_at=ownership.transferred_at,
            next_run_at_ts=stored.next_run_at_ts,
            error=stored.error,
        )

    async def reached(name: str, act: OwnershipAct) -> StoredSchedule | None:
        """The schedule ``name`` where the acting principal may do ``act`` on it, ``None`` where it is not reached."""
        stored = await store.read(name)
        if stored is None:
            return None
        try:
            await tai42_app.ownership.check(owned_schedule(stored), act, name=name)
        except RecordOutOfReachError:
            return None
        return stored

    async def stored_by_name() -> list[StoredSchedule]:
        """Every stored schedule by name: a store promises no order."""
        return sorted(await store.read_all(), key=lambda stored: stored.name)

    async def owner_wrote[T](name: str, act: OwnershipAct, write: Callable[[StoredSchedule], Awaitable[T]]) -> T | None:
        """``write`` made as the owner's ``act`` on the schedule ``name`` under its lock; ``None`` where not reached.

        ``write`` is handed the schedule as read under the lock.
        """
        locked: list[StoredSchedule] = []

        async def read() -> OwnedSchedule:
            stored = await store.read(name)
            if stored is None:
                raise RecordOutOfReachError(SCHEDULE_KIND, name)
            locked.append(stored)
            return owned_schedule(stored)

        try:
            async with tai42_app.ownership.owners_write(SCHEDULE_KIND, name, act, read=read):
                return await write(locked[-1])
        except RecordOutOfReachError:
            return None

    @tool
    async def backend_list_schedules() -> list[dict[str, Any]]:
        """List every schedule in the caller's reach, paused or not, by name.

        Each row carries the schedule's ``name``, the ``target_kind`` and ``target_name`` it fires, its ``cadence``,
        ``paused``, its ownership fields (``enabled``, ``owner``, ``visibility``,
        ``shared_with``), its next run (``next_run_at_ts`` and ``next_run_at_iso``, ``None`` when
        it has none) and its last scheduling ``error`` — never its arguments. A paused schedule's next
        run is the one it makes if resumed before then.
        """
        keyed = [(stored, owned_schedule(stored)) for stored in await stored_by_name()]
        reached = await tai42_app.ownership.in_reach(keyed)
        return [listing_row(stored).model_dump(mode="json") for stored, _ in reached]

    @tool
    async def backend_get_schedule(name: str) -> dict[str, Any]:
        """Get one schedule: its listing row plus the ``args`` and ``kwargs`` it fires its target with.

        Replies ``{"status": "not_found", "name": name}`` when no schedule of that name is in the
        caller's reach; a disabled schedule the caller reads as a sharee is refused.
        """
        stored = await reached(name, OwnershipAct.READ)
        if stored is None:
            return status("not_found", name)
        row = listing_row(stored)
        _, _, kwargs = split_fired_target(stored.name, stored.kwargs, settings().tool_name_arg)
        detail = ScheduleDetail(**row.model_dump(exclude={"next_run_at_iso"}), args=stored.args, kwargs=kwargs)
        return detail.model_dump(mode="json")

    @tool
    async def backend_update_schedule(
        name: str,
        new_schedule: int | float | str | dict[str, Any] | None = None,
        next_run_in_ms: int | None = None,
        next_run_at_ts: float | None = None,
    ) -> dict[str, Any]:
        """Change a schedule's cadence, its next run, or both, in one step.

        - ``new_schedule``: seconds (int/float), a 5-field crontab string, or a cadence dict; the
          new cadence. Omitted, the cadence is kept.
        - ``next_run_in_ms``: the next run, in milliseconds from now.
        - ``next_run_at_ts``: the next run, as a POSIX timestamp in seconds. Ignored when
          ``next_run_in_ms`` is given.

        A next run already past is due at once; one before 1970 or after the year 9999 is refused.

        A new cadence without a next run first runs at its next time from now: one interval on, or the
        crontab's next match. Replies ``{"status": "updated", "name", "previous_schedule", "new_schedule",
        "next_run_at_ts", "next_run_at_iso"}``; ``{"status": "skipped", "name", "message"}`` when
        nothing is given; ``{"status": "not_found", "name"}`` when no schedule of that name is the
        caller's own.
        """
        previous = await reached(name, OwnershipAct.EDIT)
        if previous is None:
            return status("not_found", name)
        if new_schedule is None and next_run_in_ms is None and next_run_at_ts is None:
            return {**status("skipped", name), "message": NO_CHANGES}
        cadence = None
        if new_schedule is not None:
            cadence = normalize_schedule(new_schedule)
            check_cadence_supported(store, cadence, label)
        if next_run_in_ms is not None:
            next_run_at_ts = datetime.now(UTC).timestamp() + next_run_in_ms / 1000.0
        if next_run_at_ts is not None:
            check_next_run_supported(next_run_at_ts)
        updated = await owner_wrote(
            name, OwnershipAct.EDIT, lambda _: store.update(name, cadence=cadence, next_run_at_ts=next_run_at_ts)
        )
        if not updated:
            return status("not_found", name)
        current = await store.read(name)
        if current is None:
            return status("not_found", name)
        row = listing_row(current)
        return {
            **status("updated", name),
            "previous_schedule": previous.cadence.model_dump(mode="json"),
            "new_schedule": row.cadence.model_dump(mode="json"),
            "next_run_at_ts": row.next_run_at_ts,
            "next_run_at_iso": row.next_run_at_iso,
        }

    @tool
    async def backend_resume_schedule(name: str) -> dict[str, Any]:
        """Resume a paused schedule, so it fires on its cadence again; the runs it missed are not made up.

        Replies ``{"status": "resumed", "name"}``, or ``not_found`` when no schedule of that name
        is the caller's own. On a backend that holds no paused schedule, no stored schedule is
        paused, and nothing is written.
        """
        stored = await reached(name, OwnershipAct.EDIT)
        if stored is None:
            return status("not_found", name)
        if not store.holds_paused:
            return status("resumed", name)
        resumed = await owner_wrote(name, OwnershipAct.EDIT, lambda _: store.set_paused(name, False))
        return status("resumed" if resumed else "not_found", name)

    @tool
    async def backend_pause_schedule(name: str) -> dict[str, Any]:
        """Pause a schedule: it is kept, and fires no more until it is resumed.

        Replies ``{"status": "paused", "name"}``, or ``not_found`` when no schedule of that name
        is the caller's own. A backend that holds no paused schedule refuses the call with
        ``UnsupportedBackendTool`` and leaves the schedule as it is.
        """
        if not store.holds_paused:
            raise UnsupportedBackendTool(label, "backend_pause_schedule")
        paused = await owner_wrote(name, OwnershipAct.EDIT, lambda _: store.set_paused(name, True))
        return status("paused" if paused else "not_found", name)

    @tool
    async def backend_run_schedule_now(name: str) -> dict[str, Any]:
        """Run a schedule once at once, its cadence and its next run kept, a paused one staying paused.

        The run is a use of the schedule.
        Replies ``{"status": "queued", "name"}``, or ``not_found`` when no schedule of that name is
        in the caller's reach; a disabled schedule is refused ``schedule <name> is disabled``.
        """
        if await reached(name, OwnershipAct.USE) is None:
            return status("not_found", name)
        return status("queued" if await store.run_now(name) else "not_found", name)

    @tool
    async def backend_schedule_exists(name: str) -> bool:
        """Whether a schedule with the given name is in the caller's reach."""
        try:
            return await reached(name, OwnershipAct.READ) is not None
        except RecordDisabledError:
            return True

    @tool
    async def backend_delete_schedule(name: str) -> dict[str, Any]:
        """Delete a schedule, its owner's act. The media its stored input held go with it.

        Replies ``{"status": "deleted", "name"}``, or ``not_found`` when no schedule of that name is
        the caller's own.
        """
        deleted = await owner_wrote(name, OwnershipAct.DELETE, lambda stored: removed_schedule(store, stored))
        return status("deleted" if deleted else "not_found", name)

    async def reshare_schedule(name: str, share_with: list[str] | Literal["*"] | None) -> dict[str, Any]:
        async def reshare(stored: StoredSchedule) -> OwnedSchedule | None:
            updated = owned_schedule(stored).reshared(share_with)
            await tai42_app.ownership.check_share_with(share_with)
            return updated if await store.set_ownership(name, updated) else None

        updated = await owner_wrote(name, sharing_act(share_with), reshare)
        if updated is None:
            return status("not_found", name)
        return {
            **status("shared" if updated.visibility == "shared" else "private", name),
            "shared_with": updated.shared_with,
        }

    @tool
    async def backend_share_schedule(name: str, share_with: list[str] | Literal["*"]) -> dict[str, Any]:
        """Share a schedule with the principals named, or with ``"*"`` (the whole deployment), its owner's act.

        A principal that does not exist is refused ``principal <id> does not exist``, and ``"*"`` to a caller
        who may not share with everyone; nothing is shared then.
        Replies ``{"status": "shared", "name", "shared_with"}``, or ``not_found`` when no schedule
        of that name is the caller's own.
        """
        return await reshare_schedule(name, share_with)

    @tool
    async def backend_unshare_schedule(name: str) -> dict[str, Any]:
        """Return a schedule to private, its owner's act.

        Replies ``{"status": "private", "name", "shared_with": null}``, or ``not_found`` when no
        schedule of that name is the caller's own.
        """
        return await reshare_schedule(name, None)

    @tool
    async def backend_write_input_schedule(
        name: str,
        target_kind: Literal["session", "agent"],
        target_name: str,
        cadence: dict[str, Any],
        kwargs: dict[str, Any],
    ) -> None:
        """Write the recurring schedule ``name`` whose fires hand an input to a session or an agent, its owner's act.

        The write half of the platform's schedule create for a target that runs no tool: ``kwargs`` are the
        reserved door stamps the create door decided (the input, the subject, the binding, the identity and the
        start program), written as given. A dispatch no platform door entered is refused with
        ``ReservedScheduleKeyError`` before anything is written. A new name is owned by the owner the write decided;
        a name already stored is its owner's edit, its ownership kept.
        """
        assert_platform_schedule_write()
        check_name_supported(store, name, label)
        record_cadence = SCHEDULE_CADENCE_ADAPTER.validate_python(cadence)
        check_cadence_supported(store, record_cadence, label)
        async with written_ownership(store, name) as ownership:
            await store.write(
                ScheduleRecord(
                    name=name,
                    target_kind=target_kind,
                    target_name=target_name,
                    kwargs=kwargs,
                    cadence=record_cadence,
                    paused=False,
                    ownership=ownership,
                )
            )

    @tool
    async def backend_export_schedules() -> list[dict[str, Any]]:
        """Export every schedule, by name, as a ``ScheduleRecord`` dump that ``backend_import_schedules`` takes back.

        Each record carries the schedule's ``name``, the ``target_kind`` and ``target_name`` it fires, its ``args`` and
        ``kwargs``, its ``cadence``, ``paused`` and its ``ownership`` — its definition, never its
        runtime state. Entered by the platform's own export alone; a direct dispatch is refused with
        ``DirectScheduleExportError`` before any schedule is read.
        """
        assert_platform_schedule_export()
        records: list[dict[str, Any]] = []
        for stored in await stored_by_name():
            target_kind, target_name, kwargs = split_fired_target(stored.name, stored.kwargs, settings().tool_name_arg)
            record = ScheduleRecord(
                name=stored.name,
                target_kind=target_kind,
                target_name=target_name,
                args=stored.args,
                kwargs=kwargs,
                cadence=stored.cadence,
                paused=stored.paused,
                ownership=stored.ownership,
            )
            records.append(record.model_dump(mode="json"))
        return records

    @tool
    async def backend_import_schedules(
        schedules: list[dict[str, Any]], mode: ScheduleImportMode = "skip"
    ) -> dict[str, Any]:
        """Write schedule records produced by ``backend_export_schedules`` for the platform door that entered it.

        The backend half of the platform's own schedule write (the backup restore): that door
        decided each record's ownership and reserved kwargs, which are written as given. A dispatch
        no platform door entered is refused with ``ReservedScheduleKeyError`` before any record is
        read, nothing written.

        Each entry is validated as a ``ScheduleRecord``, its ownership and ``runs_as`` pair as the
        one ownership check reads them, and written as the schedule of its name, its ``args`` and
        ``kwargs`` as the JSON data a job carries. Under ``mode="skip"`` (the default) a name already
        stored is left untouched and its row's index listed in ``skipped_existing``; under
        ``overwrite`` it is replaced. A new name is created under both.

        A record the backend cannot represent is refused as an error row before any write: a name
        its store cannot hold, a cadence its scheduler cannot fire, and a paused record on a backend
        that holds no paused schedule (counted in ``skipped`` too). A record that fails validation, whose arguments have
        no faithful JSON form, or whose write fails is an error row with its reason; the other
        records still import.

        Replies a ``ScheduleImportReport`` dump: ``created``, ``updated``, ``skipped``,
        ``skipped_existing`` and ``errors`` (each ``{"index", "name", "error"}``).
        """
        assert_platform_schedule_write()
        created = updated = skipped = 0
        skipped_existing: list[int] = []
        errors: list[ScheduleImportError] = []
        for index, entry in enumerate(schedules):
            raw_name = entry.get("name") if isinstance(entry, dict) else None
            entry_name = raw_name if isinstance(raw_name, str) else None
            try:
                record = ScheduleRecord.model_validate(entry)
                owned_schedule(record)
                job_args, job_kwargs = job_arguments(record.args, record.kwargs)
                record = record.model_copy(update={"args": job_args, "kwargs": job_kwargs})
                check_name_supported(store, record.name, label)
                check_cadence_supported(store, record.cadence, label)
                if record.paused and not store.holds_paused:
                    skipped += 1
                    errors.append(
                        ScheduleImportError(
                            index=index, name=record.name, error=paused_import_refusal(record.name, label)
                        )
                    )
                    continue
                exists = await store.exists(record.name)
                if exists and mode == "skip":
                    skipped_existing.append(index)
                    continue
                await store.write(record)
                if exists:
                    updated += 1
                else:
                    created += 1
            except Exception as exc:
                errors.append(ScheduleImportError(index=index, name=entry_name, error=repr(exc)))
        return ScheduleImportReport(
            created=created, updated=updated, skipped=skipped, skipped_existing=skipped_existing, errors=errors
        ).model_dump()


async def removed_schedule(store: ScheduleStore, stored: StoredSchedule) -> bool:
    """Remove the schedule ``stored`` and let go of the media its stored input holds; whether one was stored."""
    held = pop_schedule_input(dict(stored.kwargs))
    if held is None or not held.attachments:
        return await store.delete(stored.name)
    async with tai42_app.media.record_media_let_go("schedule", stored.name, held.attachments, ()):
        return await store.delete(stored.name)


def _targets_gone(removed: RemovedRecords) -> dict[tuple[ConversationTargetKind, str], str]:
    """The words of each target a schedule may name that went with ``removed``, by the target's kind and name.

    An agent template or a session is a target by its record's name, a tool by the name it was served under.
    """
    gone: dict[tuple[ConversationTargetKind, str], str] = {
        ("tool", name): held_name_gone("tool", name) for name in removed.served_names
    }
    if removed.kind == AGENT_TEMPLATE_KIND:
        gone |= {("agent", name): held_name_gone(removed.kind.noun.one, name) for name in removed.names}
    if removed.kind == SESSION_KIND:
        gone |= {("session", name): held_name_gone(removed.kind.noun.one, name) for name in removed.names}
    return gone


async def _pause_schedules_on(
    store: ScheduleStore,
    gone: dict[tuple[ConversationTargetKind, str], str],
    tool_name_arg: str,
    lock: LockRecords,
) -> None:
    """Pause each schedule whose target is one of ``gone``, the target's words its row's error.

    The schedules are locked, then read again, so one deleted or pointed at another target since the
    listing is left as it is. A store that holds no paused schedule takes the error alone.
    """

    def words_for(stored: StoredSchedule) -> str | None:
        target_kind, target_name, _ = split_fired_target(stored.name, stored.kwargs, tool_name_arg)
        return gone.get((target_kind, target_name))

    if not gone:
        return
    candidates = [stored.name for stored in await store.read_all() if words_for(stored) is not None]
    if not candidates:
        return
    await lock(candidates)
    for name in candidates:
        stored = await store.read(name)
        words = None if stored is None else words_for(stored)
        if words is None:
            continue
        if store.holds_paused:
            await store.set_paused(name, True)
        await record_fire_error(store, name, words)


def schedule_registration(
    store: ScheduleStore, settings: Callable[[], BackendDispatchSettings]
) -> OwnedKindRegistration:
    """The schedule kind's ownership registration over ``store``.

    ``settings`` is read for the argument the stored job kwargs carry the fired target under.
    """

    async def read_all() -> list[tuple[str, OwnedSchedule]]:
        return [(stored.name, owned_schedule(stored)) for stored in await store.read_all()]

    async def rewrite(name: str, _as_read: OwnedSchedule, record: OwnedSchedule) -> None:
        if not await store.set_ownership(name, record):
            raise RecordOutOfReachError(SCHEDULE_KIND, name)

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        stored = {schedule.name: schedule for schedule in await store.read_all()}
        leaving = records_to_remove(owner, names, ((name, schedule.ownership) for name, schedule in stored.items()))
        for name, ownership in leaving.items():
            if ownership is not None:
                await removed_schedule(store, stored[name])
        return list(leaving)

    async def told(removed: RemovedRecords, lock: LockRecords) -> None:
        await _pause_schedules_on(store, _targets_gone(removed), settings().tool_name_arg, lock)

    return whole_store_registration(
        SCHEDULE_KIND,
        read_all=read_all,
        rewrite=rewrite,
        remove_with_owner=remove_with_owner,
        told=told,
        share_route="/api/schedules/{schedule_name}/share",
    )
