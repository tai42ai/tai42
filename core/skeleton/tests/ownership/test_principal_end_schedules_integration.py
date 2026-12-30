"""A REAL Postgres exercise of a removal's reach into the schedules others keep on what it removes.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast

import pytest
from tai42_contract.accounts import OwnedChoice
from tai42_contract.backend import IntervalCadence, OwnedSchedule, ScheduleOwnership, ScheduleRowError, StoredSchedule
from tai42_contract.backend.schedule_store import ScheduleStore
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.ownership import LockRecords, OwnedKind, OwnedRecord, RemovedRecords
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_kit.backend.schedule_tools import schedule_registration
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.ownership import whole_store_registration
from tai42_kit.utils.schedule_subject import SCHEDULE_TARGET_KIND_ARG
from tests._store_sql import fetch_store_value

from tai42_skeleton.access_control import principal_lifecycle
from tai42_skeleton.app import instance
from tai42_skeleton.db.lock_keys import OWNED_RECORD_LOCK_NAMESPACE

from .._fakes.team_kinds import WIDGETS, TeamKindStore, removal_from
from ._acts_world import ActsWorld, acting_as, acts_world, add_session

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

_SETTINGS = BackendDispatchSettings()


class _Agent(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = AGENT_TEMPLATE_KIND


class _Schedules:
    """The calls an account's end makes on a schedule store, over rows in memory."""

    holds_paused = True

    def __init__(self) -> None:
        self.rows: dict[str, StoredSchedule] = {}

    def add(self, name: str, owner: str, target_kind: ConversationTargetKind, target_name: str) -> None:
        self.rows[name] = StoredSchedule(
            name=name,
            kwargs={_SETTINGS.tool_name_arg: target_name, SCHEDULE_TARGET_KIND_ARG: target_kind},
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=ScheduleOwnership(owner=owner, visibility="private", enabled=True, shared_with=None),
        )

    def _change(self, name: str, **fields: Any) -> bool:
        self.rows[name] = self.rows[name].model_copy(update=fields)
        return True

    async def read(self, name: str) -> StoredSchedule | None:
        return self.rows.get(name)

    async def read_all(self) -> list[StoredSchedule]:
        return list(self.rows.values())

    async def set_paused(self, name: str, paused: bool) -> bool:
        return self._change(name, paused=paused)

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        return self._change(name, error=error)

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        return self._change(name, ownership=record.stored_ownership())

    def reads(self) -> dict[str, tuple[bool, str | None]]:
        """Each row's pause and its error's text."""
        return {name: (row.paused, row.error and row.error.message) for name, row in self.rows.items()}


@pytest.mark.parametrize("choice", ["delete", "keep"])
async def test_a_removal_pauses_the_schedules_others_keep_on_what_it_removed(
    acts_world: ActsWorld, choice: OwnedChoice
) -> None:
    world = acts_world
    agents = TeamKindStore({"helper": _Agent(owner=world.maker, visibility="shared", shared_with="*")})
    schedules = _Schedules()

    instance.app.ownership.register(
        whole_store_registration(
            AGENT_TEMPLATE_KIND,
            read_all=agents.read_all,
            rewrite=agents.rewrite,
            remove_with_owner=removal_from(agents.records),
        )
    )
    instance.app.ownership.register(schedule_registration(cast("ScheduleStore", schedules), lambda: _SETTINGS))
    session = await add_session(world.maker)
    schedules.add("at-agent", world.second_admin, "agent", "helper")
    schedules.add("at-session", world.second_admin, "session", session)
    schedules.add("at-tool", world.second_admin, "tool", "helper")

    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, choice)

    deleted = (True, "agent helper does not exist (deleted)")
    assert schedules.reads() == {
        "at-agent": deleted if choice == "delete" else (False, None),
        "at-session": (True, f"session {session} does not exist (deleted)"),
        "at-tool": (False, None),
    }


async def _records_locked_on_the_end_s_transaction() -> object:
    """How many records' locks the transaction holding a share of the principal guard's lock holds, read beside it."""
    return await fetch_store_value(
        "SELECT count(*) FROM pg_locks AS record JOIN pg_locks AS guard USING (pid) "
        "WHERE record.locktype = 'advisory' AND record.classid = %s::oid AND record.objsubid = 2 AND record.granted "
        "AND guard.locktype = 'advisory' AND guard.mode = 'ShareLock' AND guard.granted",
        (OWNED_RECORD_LOCK_NAMESPACE,),
    )


async def test_a_kind_told_of_a_removal_locks_its_records_on_the_end_s_transaction(acts_world: ActsWorld) -> None:
    world = acts_world
    widgets = TeamKindStore({})
    held: list[object] = []

    async def told(_removed: RemovedRecords, lock: LockRecords) -> None:
        held.append(await _records_locked_on_the_end_s_transaction())
        await lock(["w-1", "w-2"])
        held.append(await _records_locked_on_the_end_s_transaction())

    instance.app.ownership.register(
        whole_store_registration(WIDGETS, read_all=widgets.read_all, rewrite=widgets.rewrite, told=told)
    )
    await add_session(world.maker)

    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, None)

    assert held == [1, 3]
    assert await _records_locked_on_the_end_s_transaction() == 0
