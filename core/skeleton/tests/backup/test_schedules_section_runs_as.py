"""The ``schedules`` restore's ``runs_as`` write rule and key scan, per row, before the backend's import."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleRecord
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STATE_BINDING_ARG,
    in_platform_schedule_write,
)

from tai42_skeleton.authz.execution import RUNS_AS_NOT_HELD
from tai42_skeleton.backup import schedules_section
from tai42_skeleton.backup.registry import import_mode

from .._fakes.binding_save_seam import patch_binding_save
from .._fakes.schedule_store import FakeScheduleStore

_UNEVALUABLE = '.identity.description == "ops"'


class _ImportTool:
    """The backend's import tool: records each forwarded batch, run only inside the platform's schedule write."""

    def __init__(self) -> None:
        self.forwarded: list[list[Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
        assert in_platform_schedule_write()
        self.forwarded.append(arguments["schedules"])
        return {
            "created": len(arguments["schedules"]),
            "updated": 0,
            "skipped": 0,
            "skipped_existing": [],
            "errors": [],
        }


pytestmark = pytest.mark.usefixtures("schedule_store")


@pytest.fixture
def import_tool(monkeypatch: pytest.MonkeyPatch) -> _ImportTool:
    tool = _ImportTool()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tool))
    return tool


@pytest.fixture
def gated_import_tool(policy_store) -> Iterator[_ImportTool]:
    """The import tool beside the storage ``policy_store`` binds, so a key's condition still renders."""
    tool = _ImportTool()
    with tai42_app.bound(SimpleNamespace(tools=tool, storage=tai42_app.storage)):
        yield tool


def _row(name: str, runs_as: str | None = None, fingerprint: str | None = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"text": "hi"}
    if runs_as is not None:
        kwargs[SCHEDULE_RUNS_AS_ARG] = runs_as
    if fingerprint is not None:
        kwargs[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] = fingerprint
    return {
        "name": name,
        "target_kind": "tool",
        "target_name": "notify",
        "args": [],
        "kwargs": kwargs,
        "cadence": {"kind": "interval", "every": 60.0, "relative": False},
        "paused": False,
        "ownership": {"owner": "deployment", "visibility": "private", "enabled": True, "shared_with": None},
    }


# -- access control off: the deployment holds no key ---------------------------------------------


async def test_a_row_naming_a_key_is_refused_with_access_control_off(import_tool: _ImportTool) -> None:
    keyed, keyless = _row("keyed", "k", "f"), _row("keyless")

    report = await schedules_section._import_schedules([keyed, keyless])

    assert import_tool.forwarded == [[keyless]]
    assert report.errors == [f"schedule 'keyed' (row 0): {RUNS_AS_NOT_HELD}"]
    assert report.skipped == 1
    assert report.created == 1


async def test_a_row_naming_a_standing_schedule_is_left_unjudged_and_the_others_keep_their_places(
    import_tool: _ImportTool, schedule_store: FakeScheduleStore
) -> None:
    schedule_store.records = [ScheduleRecord.model_validate(_row("standing"))]
    rows = [_row("standing", "k", "f"), _row("keyed", "k", "f"), _row("new")]

    report = await schedules_section._import_schedules(rows)

    assert import_tool.forwarded == [[rows[2]]]
    assert report.errors == [f"schedule 'keyed' (row 1): {RUNS_AS_NOT_HELD}"]
    assert (report.created, report.skipped, report.details["skipped_existing"]) == (1, 1, 1)


async def test_an_overwriting_restore_judges_a_row_naming_a_standing_schedule(
    import_tool: _ImportTool, schedule_store: FakeScheduleStore
) -> None:
    schedule_store.records = [ScheduleRecord.model_validate(_row("standing"))]

    with import_mode("overwrite"):
        report = await schedules_section._import_schedules([_row("standing", "k", "f")])

    assert import_tool.forwarded == [[]]
    assert report.errors == [f"schedule 'standing' (row 0): {RUNS_AS_NOT_HELD}"]


async def test_a_row_with_a_malformed_state_binding_is_refused_naming_the_rule_never_the_value(
    import_tool: _ImportTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_binding_save(monkeypatch, schedules_section)
    malformed = _row("bound")
    malformed["kwargs"][SCHEDULE_STATE_BINDING_ARG] = {"states": [], "secret": "s3cr3t"}

    report = await schedules_section._import_schedules([malformed])

    assert import_tool.forwarded == [[]]
    [error] = report.errors
    assert error.startswith("schedule 'bound' (row 0): ")
    assert "s3cr3t" not in error
    assert "input_value=" not in error
    assert "errors.pydantic.dev" not in error


# -- access control on: the key must carry a fire ------------------------------------------------


async def test_a_row_with_no_key_or_no_fingerprint_is_refused(policy_store, gated_import_tool: _ImportTool) -> None:
    policy_store.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    keyless, bare, bound = _row("keyless"), _row("bare", "k-fire"), _row("bound", "k-fire", "fp")

    report = await schedules_section._import_schedules([keyless, bare, bound])

    assert gated_import_tool.forwarded == [[bound]]
    assert report.errors[0] == "schedule 'keyless' (row 0): a schedule needs a key to run as: set runs_as"
    assert report.errors[1].startswith("schedule 'bare' (row 1): ")
    assert "names no fingerprint" in report.errors[1]
    assert report.skipped == 2
    assert report.created == 1


async def test_a_row_whose_fingerprint_no_longer_matches_is_refused(
    policy_store, gated_import_tool: _ImportTool
) -> None:
    policy_store.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F2"})
    stale, fresh = _row("stale", "svc", "F1"), _row("fresh", "svc", "F2")

    report = await schedules_section._import_schedules([stale, fresh])

    assert gated_import_tool.forwarded == [[fresh]]
    (error,) = report.errors
    assert error.startswith("schedule 'stale' (row 0): ")
    assert "no longer matches the bound identity" in error


async def test_a_row_naming_an_unusable_key_is_refused(policy_store, gated_import_tool: _ImportTool) -> None:
    policy_store.add_policy("k-blind", condition={"content": _UNEVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    blind, ghost = _row("blind", "k-blind", "fp"), _row("ghost", "k-ghost", "fp")

    report = await schedules_section._import_schedules([blind, ghost])

    assert gated_import_tool.forwarded == [[]]
    assert "unusable at a fire" in report.errors[0]
    assert "has no policy" in report.errors[1]
    assert report.skipped == 2


async def test_one_key_named_by_two_rows_is_read_once(policy_store, gated_import_tool: _ImportTool) -> None:
    policy_store.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    first, second = _row("first", "k-fire", "fp"), _row("second", "k-fire", "fp")

    report = await schedules_section._import_schedules([first, second])

    assert gated_import_tool.forwarded == [[first, second]]
    assert report.errors == []
    selects = [sql for sql in policy_store.executed if sql.startswith("SELECT") and "access_control_policies" in sql]
    assert len(selects) == 1
