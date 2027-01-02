"""The schedule door against a fake scheduling backend, driven through the REAL
``run_tool`` binding.

Every case boots an ``app_context`` carrying a base tool (``demo_report``, with the fake
backend's ``schedule_task`` branch), a branch-less tool (``plain_task``), and the fake
backend's protocol tools (list/delete/import), then calls the operations directly.
The dispatch runs the real binding, so the typed cadence is VALIDATED against the branch
tool's signature. The fake backend stores each job under its OWN tool-name key (not the
platform default), so the platform reads a schedule's tool only from the contract's
``tool`` field. The base tool records every invocation, so a guard that must never reach
it is proved by an empty record.

The app re-imports the fixture modules for each ``app_context``, so the live
capture lists are read back through :func:`importlib.import_module` inside the
context rather than from a module reference bound at collection time.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from tai42_contract.backend import (
    SCHEDULE_CADENCE_KEY,
    CrontabCadence,
    IntervalCadence,
    ScheduleOwnership,
    ScheduleRecord,
)
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateSubject
from tai42_contract.template import TemplatedText
from tai42_kit.utils.schedule_subject import SCHEDULE_RETRY_ARG

from tai42_skeleton.app import tool_referees
from tai42_skeleton.app.instance import app
from tai42_skeleton.backup.schedules_section import _export_schedules, _import_schedules
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.schedule_creation import derived_schedule_name
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools import holder_kinds

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("door_context", clean_server.__name__, "access_control_off")

_TOOLS_MODULE = "tests.app._fixtures.schedule_tools"
_EXT_MODULE = "tests.app._fixtures.schedule_ext"


def _captured() -> list[dict]:
    return importlib.import_module(_EXT_MODULE).captured_schedules


def _demo_calls() -> list[dict]:
    return importlib.import_module(_TOOLS_MODULE).demo_calls


def _backend() -> Any:
    return importlib.import_module(_TOOLS_MODULE)


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "extensions_modules": [_EXT_MODULE],
            "tools": [
                {
                    "title": "sched-fxt",
                    "module": _TOOLS_MODULE,
                    "include": [
                        "demo_report",
                        "plain_task",
                        "backend_list_schedules",
                        "backend_get_schedule",
                        "backend_delete_schedule",
                        "backend_import_schedules",
                    ],
                    "extensions": {"demo_report": [["schedule_task"]]},
                }
            ],
        }
    )


_CRON = CrontabCadence(minute="0", hour="9")


async def test_a_typed_crontab_dispatches_the_vehicle_with_the_cadence_key():
    async with app.app_context(_manifest()):
        result = await schedules_ops.create_schedule("tool", "demo_report", {"payload": "x"}, cadence=_CRON)
        captured = list(_captured())
        calls = list(_demo_calls())
        rows = await schedules_ops.list_schedules()
    assert len(captured) == 1
    assert captured[0]["cadence"] == _CRON
    assert captured[0]["name"].startswith("demo_report_")
    assert captured[0]["kwargs"] == {"payload": "x", SCHEDULE_RETRY_ARG: "never_reached"}
    assert result == {"scheduled": captured[0]["name"]}
    assert calls == []
    assert [(row["name"], row["target_name"], row["cadence"]) for row in rows] == [
        (captured[0]["name"], "demo_report", _CRON.model_dump(mode="json"))
    ]


async def test_a_typed_interval_dispatches_the_vehicle():
    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=IntervalCadence(every=30))
        captured = list(_captured())
    assert captured[0]["cadence"] == IntervalCadence(every=30.0)


async def test_the_branch_receives_the_dumped_cadence_under_the_contract_key():
    async with app.app_context(_manifest()):
        dispatch, arguments = await schedules_ops._resolve_schedule_dispatch(
            "demo_report", {}, _CRON, "morning", subject=None, state_binding=None, contract=None
        )
    assert dispatch == "demo_report_schedule_task"
    assert arguments[SCHEDULE_CADENCE_KEY] == _CRON.model_dump(mode="json")


async def test_explicit_schedule_name_is_honored():
    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=_CRON, schedule_name="morning")
        captured = list(_captured())
    assert captured[0]["name"] == "morning"


async def test_the_derived_name_fingerprints_the_cadence():
    fires = {"subject": None, "state_binding": None, "contract": None}
    a = derived_schedule_name("demo_report", {}, _CRON, **fires)
    b = derived_schedule_name("demo_report", {}, CrontabCadence(minute="5", hour="9"), **fires)
    assert a.startswith("demo_report_")
    assert a != b
    assert a == derived_schedule_name("demo_report", {}, CrontabCadence(minute="0", hour="9"), **fires)


_SUBJECT_A: dict[str, Any] = {
    "subject": StateSubject(target_kind="agent", target_name="helper", kind="thread", key="a")
}


@pytest.mark.parametrize(
    "other",
    [
        {},
        {"subject": StateSubject(target_kind="agent", target_name="helper", kind="thread", key="b")},
        {**_SUBJECT_A, "start_expr": TemplatedText(content="{payload: 1}")},
        {**_SUBJECT_A, "cancel_expr": TemplatedText(content="null")},
        {**_SUBJECT_A, "resume_expr": TemplatedText(content="null")},
        {**_SUBJECT_A, "extras_expr": TemplatedText(content="{}")},
    ],
    ids=["no-subject", "subject", "start_expr", "cancel_expr", "resume_expr", "extras_expr"],
)
async def test_unnamed_schedules_that_fire_differently_both_stay(other: dict[str, Any]) -> None:
    async with app.app_context(_manifest()):
        for fires in (_SUBJECT_A, other, _SUBJECT_A):
            await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=_CRON, **fires)
        first, second, again = (call["name"] for call in _captured())
    assert first != second
    assert first == again


async def test_the_derived_name_fingerprints_the_state_binding() -> None:
    fires = {"subject": None, "contract": None}
    names = {
        derived_schedule_name("demo_report", {}, _CRON, state_binding=binding, **fires)
        for binding in (
            None,
            StateBinding(states=[StateAttach(state="notes")]),
            StateBinding(states=[StateAttach(state="tasks")]),
        )
    }
    assert len(names) == 3


async def test_missing_branch_raises_the_extension_error():
    # ``plain_task`` carries no ``schedule_task`` branch; scheduling it on a cadence names
    # the extension, and never runs the tool.
    async with app.app_context(_manifest()):
        with pytest.raises(NotFoundError) as caught:
            await schedules_ops.create_schedule("tool", "plain_task", {}, cadence=_CRON)
        captured = list(_captured())
    assert caught.value.message == (
        "tool 'plain_task' cannot be scheduled: its schedule vehicle is not registered — "
        "the tool must carry the backend's 'schedule_task' extension"
    )
    assert captured == []


async def test_no_cadence_dispatches_the_named_tool_once():
    # No cadence on a base tool dispatches the named tool once, unchanged, and registers
    # no schedule.
    async with app.app_context(_manifest()):
        result = await schedules_ops.create_schedule("tool", "demo_report", {"payload": "y"})
        calls = list(_demo_calls())
        captured = list(_captured())
    assert result == "y"
    assert calls == [{"payload": "y"}]
    assert captured == []


async def test_list_refuses_rows_that_are_not_schedule_list_rows():
    async with app.app_context(_manifest()):
        _backend().list_rows_override = [
            {
                "name": "n",
                "target_kind": "tool",
                "target_name": "t",
                "cadence": {"kind": "interval", "every": 5},
                "paused": False,
                "enabled": True,
                "owner": "deployment",
                "visibility": "private",
                "shared_with": None,
                "kwargs": {},
            }
        ]
        try:
            with pytest.raises(OperationFailedError) as caught:
                await schedules_ops.list_schedules()
        finally:
            _backend().list_rows_override = None
    assert caught.value.message == (
        "the scheduling backend's backend_list_schedules returned rows that are not ScheduleListRow: "
        "0: Extra inputs are not permitted"
    )


async def test_a_stored_schedule_s_tool_is_split_from_the_backend_s_own_key():
    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule("tool", "demo_report", {"payload": "x"}, cadence=_CRON, schedule_name="m")
        records = await schedules_ops.stored_schedules()
        holders = await tool_referees._schedule_referee(frozenset({"demo_report", "plain_task"}))
    assert records == [
        ScheduleRecord(
            name="m",
            target_kind="tool",
            target_name="demo_report",
            kwargs={"payload": "x", SCHEDULE_RETRY_ARG: "never_reached"},
            cadence=_CRON,
            paused=False,
            ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
        )
    ]
    assert holders == {
        "demo_report": [holder_kinds.SCHEDULE.holder(name="m", summary="schedule 'm' fires 'demo_report'")]
    }


async def test_the_stored_schedules_are_read_at_a_door_that_starts_nothing():
    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=_CRON, schedule_name="m")
        with state_context(StateContext(door="api:principals", candidates=None, thread=None)):
            records = await schedules_ops.stored_schedules()
    assert [(record.name, record.target_name) for record in records] == [("m", "demo_report")]


async def test_the_backup_section_round_trips_through_the_fake_backend():
    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule("tool", "demo_report", {}, cadence=_CRON, schedule_name="m")
        exported = await _export_schedules()
        _backend().store.clear()
        report = await _import_schedules(exported)
        again = await _import_schedules(exported)
        listed = await schedules_ops.list_schedules()
    assert exported[0]["target_name"] == "demo_report"
    assert (report.created, report.updated, report.skipped) == (1, 0, 0)
    assert again.details == {"skipped_existing": 1}
    assert [row["name"] for row in listed] == ["m"]


async def test_a_tool_is_schedulable_when_its_vehicle_is_registered():
    async with app.app_context(_manifest()):
        rows = {row["name"]: row["schedulable"] for row in await tools_ops.tool_tags()}
    assert rows["demo_report"] is True
    assert rows["plain_task"] is False
    assert rows["demo_report_schedule_task"] is False


_SUBJECT = {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}


async def test_a_subject_inside_tool_kwargs_fails_for_a_tool_without_a_subject_parameter():
    # A client that sends the schedule's subject inside ``tool_kwargs`` hands it to the tool as an
    # argument; ``demo_report`` has no ``subject`` parameter, so the real binding refuses the create.
    async with app.app_context(_manifest()):
        with pytest.raises(BadRequestError, match="unknown field subject"):
            await schedules_ops.create_schedule("tool", "demo_report", {"subject": _SUBJECT}, cadence=_CRON)
        captured = list(_captured())
    assert captured == []


async def test_a_top_level_subject_is_stamped_and_never_reaches_the_tool_arguments():
    from tai42_contract.states import StateSubject
    from tai42_kit.utils.schedule_subject import SCHEDULE_SUBJECT_ARG

    async with app.app_context(_manifest()):
        await schedules_ops.create_schedule(
            "tool", "demo_report", {"payload": "x"}, cadence=_CRON, subject=StateSubject.model_validate(_SUBJECT)
        )
        captured = list(_captured())
    assert captured[0]["kwargs"] == {
        "payload": "x",
        SCHEDULE_SUBJECT_ARG: _SUBJECT,
        SCHEDULE_RETRY_ARG: "never_reached",
    }
