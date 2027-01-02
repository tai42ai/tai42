"""Oracles for the shared fleet-broadcast primitive's pre-apply ordering.

``broadcast`` reads everything the fleet report is judged against BEFORE it runs the
publisher's own local apply: the target validation (already pinned per-op) and, for an
untargeted op, the expected-confirmation membership. The membership snapshot is the
subject here — the local apply is arbitrarily slow, and :meth:`WorkerBus.publish`
censuses only at publish time, so a worker whose presence fades across the apply would
otherwise be off both the expected set and the gap set and the op would report converged
without it. :class:`FakeBus` records each publish's ``expected_at_start``, and its census
rows carry a settable PTTL, so an apply that fades a row is exactly what these drive.
"""

from __future__ import annotations

import asyncio
import logging
from typing import cast

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult, LocalApplyResult, OpOutcome, WorkerResult
from tai42_skeleton.app.bus.ops import FleetOp, ListFailedMcps, ReloadTool
from tai42_skeleton.app.bus.worker_bus import WorkerBus
from tai42_skeleton.config.recycle_roll import RollOutcome
from tai42_skeleton.operations import _broadcast
from tai42_skeleton.operations._broadcast import broadcast, broadcast_after_change, fleet_fanout, publish_and_log
from tai42_skeleton.utils.tasks import cancel_and_wait

from .._fakes.bus import FakeBus, OutageBus, fork_child_bus

_RELOAD_TOOL = ReloadTool(op="reload_tool", kind="example_tool", name="probe")


def _install(monkeypatch: pytest.MonkeyPatch, bus: FakeBus) -> FakeBus:
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


async def _applied() -> str:
    """A local apply that changes nothing the census can see."""
    return "applied"


async def test_untargeted_membership_is_censused_before_the_local_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The window this pins: the sibling is ready+fresh when the op arrives, and its
    # presence decays below the freshness bound DURING the local apply. The snapshot is
    # read first, so the sibling is still owed a confirmation; a snapshot taken after the
    # apply (or no snapshot at all) would hand publish an empty membership and the op
    # would report converged without ever expecting it.
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))
    sibling = next(row for row in bus.rows if row.name == "serve-b")

    async def apply() -> str:
        sibling.pttl_ms = 0
        return "applied"

    await broadcast(_RELOAD_TOOL, None, apply)

    assert sibling.pttl_ms == 0
    assert bus.expected_at_start_calls == [{"serve-b": 1}]


async def test_untargeted_snapshot_excludes_self_and_gap_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # The snapshot mirrors the bus's own expected-worker gate: the publisher reports
    # itself from its local result, and a row that already fails ready+fresh carries no
    # confirmation promise — carrying one in would turn a worker that is already known
    # to be departing or quiet into a wait.
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b", "serve-c"]))
    next(row for row in bus.rows if row.name == "serve-c").pttl_ms = 0

    await broadcast(_RELOAD_TOOL, None, _applied)

    assert bus.expected_at_start_calls == [{"serve-b": 1}]


async def test_a_targeted_broadcast_carries_the_lives_its_validation_saw(monkeypatch: pytest.MonkeyPatch) -> None:
    # A target that restarts across the local apply is judged against the life the caller named,
    # read by the one census the validation takes.
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    await broadcast(_RELOAD_TOOL, ["serve-b"], _applied)

    assert bus.validate_calls == [["serve-b"]]
    assert bus.expected_at_start_calls == [{"serve-b": 1}]


async def test_op_start_census_failure_is_loud_but_never_aborts_the_op(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The snapshot is an enrichment on top of publish's own census; publish degrades a
    # dead bus to an honest unreachable report, so a census blip must not turn a
    # survivable op into a raise. It is logged, because the op then runs on exactly the
    # post-apply membership the snapshot exists to correct.
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    async def raising_census() -> dict[str, int]:
        raise ConnectionError("bus census unreachable")

    monkeypatch.setattr(bus, "expected_at_start", raising_census)

    with caplog.at_level(logging.WARNING, logger=_broadcast.logger.name):
        report = await broadcast(_RELOAD_TOOL, None, _applied)

    assert {row["name"]: row["outcome"] for row in report["results"]} == {"serve-a": "applied", "serve-b": "applied"}
    assert bus.expected_at_start_calls == [None]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == _broadcast.logger.name]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert "op-start census" in warnings[0].getMessage()


async def test_a_bus_broadcast_that_reached_no_sibling_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    # A broadcast that went over a configured bus but found no other worker on the
    # census (every sibling's presence gone by publish time) reads as exactly that,
    # never as a deployment with no bus.
    _install(monkeypatch, FakeBus(origin="serve-a", remotes=[]))
    over_the_bus = FleetResult(op="reload", results=[WorkerResult(name="serve-a", outcome=OpOutcome.applied)])
    assert fleet_fanout(over_the_bus) == {
        "mode": "local-only",
        "note": "no other worker is on the worker bus; only this worker reloaded",
    }


async def test_a_busless_broadcast_says_no_bus_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, FakeBus(origin="serve-a", remotes=[]))
    busless = FleetResult(
        op="reload", local_only=True, results=[WorkerResult(name="serve-a", outcome=OpOutcome.applied)]
    )
    assert fleet_fanout(busless) == {
        "mode": "local-only",
        "note": "no worker bus configured; only this worker reloaded",
    }


async def test_fanout_body_carries_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every serialized fanout body carries convergence: the ``ok`` computed field
    # rides through the ``fleet`` and ``unreachable`` branches; the ``local-only``
    # branch reports a single worker applying and carries no fleet dump, so no ``ok``.
    _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    partial = FleetResult(
        op="reload",
        results=[
            WorkerResult(name="serve-a", outcome=OpOutcome.applied),
            WorkerResult(name="serve-b", outcome=OpOutcome.failed, error="boom"),
        ],
    )
    fleet_body = fleet_fanout(partial)
    assert fleet_body["mode"] == "fleet"
    assert fleet_body["ok"] is False

    unreachable = FleetResult(op="reload", reachable=False, error="bus down")
    unreachable_body = fleet_fanout(unreachable)
    assert unreachable_body["mode"] == "unreachable"
    assert unreachable_body["ok"] is False

    local = FleetResult(op="reload", results=[WorkerResult(name="serve-a", outcome=OpOutcome.applied)])
    local_body = fleet_fanout(local)
    assert local_body["mode"] == "local-only"
    assert "ok" not in local_body


# -- a shared store's change, then the fleet op ------------------------------------------------


async def _failed_change() -> None:
    raise LookupError("change failed")


async def test_a_change_s_broadcast_censuses_the_fleet_before_the_change_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))
    sibling = next(row for row in bus.rows if row.name == "serve-b")

    async def change() -> str:
        sibling.pttl_ms = 0
        return "changed"

    await broadcast_after_change(_RELOAD_TOOL, change)

    assert bus.expected_at_start_calls == [{"serve-b": 1}]


async def test_a_member_s_change_runs_then_publishes_its_applied_self_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))
    publishes_before_the_change: list[int] = []

    async def change() -> str:
        publishes_before_the_change.append(len(bus.publish_calls))
        return "changed"

    answer, report = await broadcast_after_change(_RELOAD_TOOL, change)

    assert publishes_before_the_change == [0]
    assert answer == "changed"
    assert [local for _, _, local in bus.publish_calls] == [LocalApplyResult(outcome=OpOutcome.applied)]
    assert {row["name"]: row["outcome"] for row in report["results"]} == {"serve-a": "applied", "serve-b": "applied"}


async def test_a_non_member_s_change_runs_and_publishes_no_self_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    # A forked job child changes the shared store as any process does; it is never a fleet
    # target, so its member parent converges as a sibling.
    bus = _install(monkeypatch, fork_child_bus())
    changed: list[str] = []

    async def change() -> None:
        changed.append("store")

    _, report = await broadcast_after_change(_RELOAD_TOOL, change)

    assert changed == ["store"]
    assert [local for _, _, local in bus.publish_calls] == [None]
    assert [row["name"] for row in report["results"]] == ["backend-1"]


async def test_a_change_s_unnamed_failure_raises_and_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    with pytest.raises(LookupError, match="change failed"):
        await broadcast_after_change(_RELOAD_TOOL, _failed_change, publish_on_failure=(KeyError,))

    assert bus.publish_calls == []


async def test_a_member_s_named_failure_publishes_its_failed_self_entry_then_raises_with_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    with pytest.raises(_broadcast.FleetBroadcastError, match="change failed") as excinfo:
        await broadcast_after_change(_RELOAD_TOOL, _failed_change, publish_on_failure=(LookupError,))

    assert isinstance(excinfo.value.__cause__, LookupError)
    [(_, _, local)] = bus.publish_calls
    assert local is not None
    assert local.outcome == OpOutcome.failed
    assert excinfo.value.local == local
    assert {row.name for row in excinfo.value.report.results} == {"serve-a", "serve-b"}


async def test_a_non_member_s_named_failure_publishes_no_self_entry_then_raises_with_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _install(monkeypatch, fork_child_bus())

    with pytest.raises(_broadcast.FleetBroadcastError, match="change failed") as excinfo:
        await broadcast_after_change(_RELOAD_TOOL, _failed_change, publish_on_failure=(LookupError,))

    assert isinstance(excinfo.value.__cause__, LookupError)
    assert [local for _, _, local in bus.publish_calls] == [None]
    assert excinfo.value.local is None
    assert [row.name for row in excinfo.value.report.results] == ["backend-1"]


def _publish_raises(monkeypatch: pytest.MonkeyPatch, bus: FakeBus) -> None:
    async def publish(*_args: object, **_kwargs: object) -> FleetResult:
        raise RuntimeError("WRONGTYPE")

    monkeypatch.setattr(bus, "publish", publish)
    _install(monkeypatch, bus)


async def test_a_publish_that_raises_after_the_change_says_the_change_landed(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_raises(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    with pytest.raises(_broadcast.FleetBroadcastError, match="change persisted") as excinfo:
        await broadcast_after_change(_RELOAD_TOOL, _applied)

    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert excinfo.value.report == FleetResult(op="reload_tool", reachable=False, error="RuntimeError: WRONGTYPE")
    assert excinfo.value.local == LocalApplyResult(outcome=OpOutcome.applied)


async def test_a_publish_that_raises_after_a_failed_change_names_both(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_raises(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    with pytest.raises(_broadcast.FleetBroadcastError) as excinfo:
        await broadcast_after_change(_RELOAD_TOOL, _failed_change, publish_on_failure=(LookupError,))

    assert excinfo.value.report.error == (
        "RuntimeError: WRONGTYPE (local apply also failed: LookupError: change failed)"
    )


async def test_a_query_whose_publish_raises_claims_no_change(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_raises(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    with pytest.raises(RuntimeError, match=r"^WRONGTYPE$"):
        await broadcast(ListFailedMcps(op="list_failed_mcps"), None, _applied)


# -- the operation's verdict: workers still awaiting a respawn ------------------


def _row(name: str, keys: list[str] | None, outcome: str = "applied") -> WorkerResult:
    payload = None if keys is None else {"status": "ok", "env_keys": 2, "awaiting_respawn": keys}
    return WorkerResult(name=name, outcome=OpOutcome(outcome), payload=payload)


def _report(*rows: WorkerResult) -> FleetResult:
    return FleetResult(op="reload_config", results=list(rows))


_KEY = "BACKEND_MANIFEST_KEY"


def test_a_reload_that_rolls_nothing_leaves_every_listed_worker_awaiting() -> None:
    from tai42_skeleton.operations._broadcast import awaiting_respawn_after

    verdict = awaiting_respawn_after(
        _report(_row("serve-1", [_KEY]), _row("backend-1", []), _row("backend-2", None)),
        None,
        None,
        self_exit_armed=False,
    )

    assert [(w.name, w.keys) for w in verdict] == [("serve-1", [_KEY])]


def test_a_converged_roll_with_the_writer_armed_leaves_nobody_awaiting() -> None:
    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.app.recycle import RECYCLED, RecycleReport, RecycleRow
    from tai42_skeleton.operations._broadcast import awaiting_respawn_after

    roll = RecycleReport(rows=[RecycleRow(name="backend-1", kind="backend", generation_before=1, status=RECYCLED)])
    writer = WorkerIdentity(name="serve-1", kind=WorkerKind.serve, pid=1, generation=1)

    verdict = awaiting_respawn_after(
        _report(_row("serve-1", [_KEY]), _row("backend-1", [_KEY])), roll, writer, self_exit_armed=True
    )

    assert verdict == []


def test_a_stopped_roll_leaves_its_unreached_and_stopped_targets_and_the_writer_awaiting() -> None:
    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.app.recycle import RECYCLED, TIMED_OUT, RecycleReport, RecycleRow, RecycleStop
    from tai42_skeleton.operations._broadcast import awaiting_respawn_after

    roll = RecycleReport(
        rows=[
            RecycleRow(name="backend-1", kind="backend", generation_before=1, status=RECYCLED, keys=[_KEY]),
            RecycleRow(
                name="backend-2", kind="backend", generation_before=1, status=TIMED_OUT, keys=[_KEY], detail="slow"
            ),
        ],
        stopped=RecycleStop(kind="backend", name="backend-2", detail="slow"),
    )
    writer = WorkerIdentity(name="serve-1", kind=WorkerKind.serve, pid=1, generation=1)
    report = _report(
        _row("serve-1", [_KEY]), _row("backend-1", [_KEY]), _row("backend-2", [_KEY]), _row("serve-2", [_KEY])
    )

    verdict = awaiting_respawn_after(report, roll, writer, self_exit_armed=False)

    assert [w.name for w in verdict] == ["backend-2", "serve-1", "serve-2"]


def test_a_target_whose_exit_is_deferred_to_its_own_change_is_not_awaiting_a_respawn() -> None:
    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.app.recycle import RECYCLED, SELF_DEFERRED, RecycleReport, RecycleRow
    from tai42_skeleton.operations._broadcast import awaiting_respawn_after

    # The joiner's roll reached serve-1 while serve-1's own change was rolling: serve-1's own
    # operation reports whether serve-1 converged, so the joiner's verdict leaves it out.
    roll = RecycleReport(
        rows=[
            RecycleRow(
                name="serve-1",
                kind="serve",
                generation_before=1,
                status=SELF_DEFERRED,
                keys=[_KEY],
                detail="its exit is deferred to its own in-flight change: the env change",
            ),
            RecycleRow(name="serve-2", kind="serve", generation_before=1, status=RECYCLED, keys=[_KEY]),
        ]
    )
    joiner = WorkerIdentity(name="backend-1", kind=WorkerKind.backend, pid=1, generation=2)

    verdict = awaiting_respawn_after(
        _report(_row("backend-1", []), _row("serve-1", [_KEY]), _row("serve-2", [_KEY])),
        roll,
        joiner,
        self_exit_armed=False,
    )

    assert verdict == []


def _writer_moved_roll(*, armed: bool) -> RollOutcome:
    """A roll that converged on ``backend-1`` after a reload whose writer ``serve-1`` reports the key moved."""
    from tai42_skeleton.app.bus.models import WorkerIdentity, WorkerKind
    from tai42_skeleton.app.recycle import RECYCLED, RecycleReport, RecycleRow
    from tai42_skeleton.config.recycle_policy import RecycleDecision, RecycleReason, ReportedKeys

    return RollOutcome(
        decision=RecycleDecision(
            writer=WorkerIdentity(name="serve-1", kind=WorkerKind.serve, pid=1, generation=2),
            reported={"backend-1": ReportedKeys(generation=1, keys=(_KEY,))},
            unconfirmed={},
            clean=frozenset(),
            writer_reason=RecycleReason(keys=(_KEY,)),
            withheld={},
            addressed=None,
            report_unreachable=False,
        ),
        recycle=RecycleReport(
            rows=[RecycleRow(name="backend-1", kind="backend", generation_before=1, status=RECYCLED, keys=[_KEY])]
        ),
        awaiting_respawn=[],
        self_exit_armed=armed,
    )


@pytest.mark.parametrize("armed", [True, False])
def test_an_applied_result_and_its_reply_state_the_writers_exit_as_its_roll_armed_it(armed: bool) -> None:
    from tai42_skeleton.config.service.results import ApplyResult
    from tai42_skeleton.operations._broadcast import apply_response

    roll = _writer_moved_roll(armed=armed)
    result = ApplyResult(fleet=_report(), local={"status": "ok", "env_keys": 1, "awaiting_respawn": []}).rolled(roll)

    assert result.self_exit_armed is armed
    rows = apply_response(result)["recycle"]["recycle"]
    assert [(row["name"], row["status"]) for row in rows][-1] == (
        ("serve-1", "self-deferred") if armed else ("backend-1", "recycled")
    )


@pytest.mark.parametrize("armed", [True, False])
def test_a_profile_apply_outcome_and_its_reply_state_the_writers_exit_as_its_roll_armed_it(
    armed: bool,
) -> None:
    from tai42_skeleton.config.service.results import ProfileApplyOutcome
    from tai42_skeleton.operations._broadcast import profile_apply_response

    roll = _writer_moved_roll(armed=armed)
    outcome = ProfileApplyOutcome(
        hot=[],
        decision=roll.decision,
        recycle=roll.recycle,
        fleet=_report(),
        awaiting_respawn=roll.awaiting_respawn,
        self_exit_armed=roll.self_exit_armed,
    )

    rows = profile_apply_response(outcome)["recycle"]
    assert [(row["name"], row["status"]) for row in rows][-1] == (
        ("serve-1", "self-deferred") if armed else ("backend-1", "recycled")
    )


def test_the_awaiting_verdict_is_logged_once_naming_every_worker(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from tai42_contract.responses import AwaitingWorker

    from tai42_skeleton.operations._broadcast import log_awaiting_respawn

    with caplog.at_level(logging.ERROR):
        log_awaiting_respawn([], withheld=set())
        log_awaiting_respawn(
            [AwaitingWorker(name="backend-2", keys=[_KEY]), AwaitingWorker(name="serve-1", keys=[_KEY])],
            withheld=set(),
        )

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == [
        "worker(s) awaiting a respawn — recycle-class key(s) changed in the stored env since they were bound and "
        "nothing in this operation respawns them: backend-2 (BACKEND_MANIFEST_KEY), serve-1 (BACKEND_MANIFEST_KEY) — "
        "restart each through the deployment's supervisor (bare: restart the server)"
    ]


def test_a_withheld_worker_is_told_to_fix_the_stored_config_before_any_restart(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from tai42_contract.responses import AwaitingWorker

    from tai42_skeleton.operations._broadcast import log_awaiting_respawn

    with caplog.at_level(logging.ERROR):
        log_awaiting_respawn(
            [AwaitingWorker(name="backend-2", keys=[_KEY]), AwaitingWorker(name="serve-2", keys=[_KEY])],
            withheld={"serve-2"},
        )

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == [
        "worker(s) awaiting a respawn — recycle-class key(s) changed in the stored env since they were bound and "
        "nothing in this operation respawns them: backend-2 (BACKEND_MANIFEST_KEY) — "
        "restart each through the deployment's supervisor (bare: restart the server)",
        "worker(s) whose reload was refused at its epoch build — the stored config did not build on them, so each "
        "keeps serving its current config, its recycle-class key(s) changed in the stored env since they were "
        "bound: serve-2 (BACKEND_MANIFEST_KEY) — fix the stored config, or the cause the build error names, "
        "before restarting any of them",
    ]


async def test_a_non_member_publisher_applies_nothing_locally_and_its_member_converges_as_a_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fork child is never a fleet target: it has no serving surface of its own, so the
    # whole-fleet op runs no local apply there and publishes with no self entry; the member
    # parent applies it as a sibling.
    bus = _install(monkeypatch, fork_child_bus())
    applied: list[str] = []

    async def apply() -> str:
        applied.append("local")
        return "applied"

    body = await broadcast(_RELOAD_TOOL, None, apply)

    assert applied == []
    assert [call[2] for call in bus.publish_calls] == [None]
    assert [row["name"] for row in body["results"]] == ["backend-1"]


async def test_the_writer_exit_of_a_member_marks_it_recycling_and_pulls_its_own_latch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tai42_skeleton.app.writer_exit import WRITER_EXIT_REASON, writer_exit_scope

    bus = _install(monkeypatch, FakeBus(origin="serve-a"))

    with writer_exit_scope() as exits:
        exits.hold_exit(cast("WorkerBus", bus), "the env change")
        exits.owe(cast("WorkerBus", bus))
        await exits.settle()

    assert bus.recycling_marks == 1
    assert bus.exit_requests == [WRITER_EXIT_REASON]
    assert bus.publish_calls == []


async def test_a_preset_fan_out_from_a_non_member_carries_no_self_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    # A preset write run inside a forked job child: the child is never a fleet target, so its
    # reload and removal fan-outs publish no self entry and the member parent loads the change as
    # a sibling.
    from tai42_skeleton.operations.presets import fanout

    bus = _install(monkeypatch, fork_child_bus())

    reloaded = await fanout._fanout_reload("p1", None)
    removed = await fanout._fanout_remove("p1", None)

    assert [call[2] for call in bus.publish_calls] == [None, None]
    assert [row.name for row in reloaded.results] == ["backend-1"]
    assert [row.name for row in removed.results] == ["backend-1"]


async def test_a_preset_fan_out_from_a_member_carries_its_applied_self_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.operations.presets import fanout

    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    await fanout._fanout_reload("p1", None)

    local = bus.publish_calls[0][2]
    assert local is not None
    assert local.outcome == OpOutcome.applied


async def test_an_unconfirmed_sibling_of_a_preset_fan_out_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from tai42_skeleton.operations.presets import fanout

    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    async def unconfirmed(op: FleetOp, *_args: object, **_kwargs: object) -> FleetResult:
        return FleetResult(op=op.op, results=[WorkerResult(name="serve-b", outcome=OpOutcome.missing)])

    monkeypatch.setattr(bus, "publish", unconfirmed)

    with caplog.at_level(logging.ERROR):
        await fanout._fanout_reload("p1", None)
        await fanout._fanout_remove("p1", None)

    lines = [m for m in caplog.messages if "did not fully converge" in m]
    assert [("'reload_tool'" in line, "'remove_tool'" in line) for line in lines] == [(True, False), (False, True)]


def _handed_off_roll() -> RollOutcome:
    """A roll ``serve-1`` handed to its member ``backend-1``: decided, not rolled in the change."""
    roll = _writer_moved_roll(armed=False)
    return RollOutcome(
        decision=roll.decision, recycle=None, awaiting_respawn=[], self_exit_armed=False, deferred_to="backend-1"
    )


def test_a_handed_off_roll_reads_deferred_to_its_member_on_every_reply() -> None:
    from tai42_skeleton.config.service.results import ApplyResult, ProfileApplyOutcome
    from tai42_skeleton.operations._broadcast import apply_response, profile_apply_response, roll_outcome_body

    roll = _handed_off_roll()
    result = ApplyResult(fleet=_report(), local={"status": "ok", "env_keys": 1, "awaiting_respawn": []}).rolled(roll)
    outcome = ProfileApplyOutcome(
        hot=[],
        decision=roll.decision,
        recycle=None,
        fleet=_report(),
        awaiting_respawn=[],
        self_exit_armed=False,
        roll_deferred=True,
        roll_deferred_to="backend-1",
    )

    applied = apply_response(result)
    assert (applied["recycle"], applied["awaiting_respawn"]) == (None, [])
    assert (applied["roll_deferred"], applied["roll_deferred_to"]) == (True, "backend-1")
    assert roll_outcome_body(roll) == {
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": True,
        "roll_deferred_to": "backend-1",
    }
    profiled = profile_apply_response(outcome)
    assert (profiled["recycle"], profiled["recycle_stopped"]) == ([], None)
    assert (profiled["roll_deferred"], profiled["roll_deferred_to"]) == (True, "backend-1")


def test_a_roll_run_in_its_change_reads_deferred_to_nobody() -> None:
    from tai42_skeleton.operations._broadcast import roll_outcome_body

    body = roll_outcome_body(_writer_moved_roll(armed=True))

    assert (body["roll_deferred"], body["roll_deferred_to"]) == (False, None)
    assert roll_outcome_body(None) == {
        "recycle": None,
        "awaiting_respawn": [],
        "roll_deferred": False,
        "roll_deferred_to": None,
    }


async def _publish_a_reload(bus: FakeBus) -> FleetResult:
    return await publish_and_log(
        cast("WorkerBus", bus),
        _RELOAD_TOOL,
        None,
        LocalApplyResult(outcome=OpOutcome.applied),
        expected_at_start={"serve-b": 1},
    )


async def test_publish_and_log_awaits_the_fleet_outside_a_start(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))

    report = await _publish_a_reload(bus)

    assert [row.name for row in report.results] == ["serve-a", "serve-b"]
    assert bus.expected_at_start_calls == [{"serve-b": 1}]
    assert instance.app._startup_publishes == set()


async def test_publish_and_log_at_a_start_answers_for_this_worker_alone_once_the_frame_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))
    monkeypatch.setattr(instance.app, "_starting", True)
    owned: list[asyncio.Task[FleetResult]] = []
    monkeypatch.setattr(instance.app, "own_startup_publish", owned.append)

    report = await _publish_a_reload(bus)

    assert [(row.name, row.outcome) for row in report.results] == [("serve-a", OpOutcome.applied)]
    assert bus.expected_at_start_calls == [{"serve-b": 1}]
    (task,) = owned
    assert [row.name for row in (await task).results] == ["serve-a", "serve-b"]


async def test_publish_and_log_at_a_start_answers_with_the_publish_s_own_outcome_where_nothing_was_sent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(instance.app, "_starting", True)
    severed = OutageBus(origin="serve-a", remotes=["serve-b"])
    severed.down = True
    _install(monkeypatch, severed)

    report = await _publish_a_reload(severed)

    assert not report.reachable
    assert instance.app._startup_publishes == set()

    refusing = FakeBus(origin="serve-a", remotes=["serve-b"])
    _publish_raises(monkeypatch, refusing)

    with pytest.raises(RuntimeError, match="WRONGTYPE"):
        await _publish_a_reload(refusing)
    assert instance.app._startup_publishes == set()
    # The caller has the error, so the task's owner logs none.
    assert "terminated with an exception" not in caplog.text


async def test_a_start_cancelled_before_its_send_leaves_the_publish_to_the_apps_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _install(monkeypatch, FakeBus(origin="serve-a", remotes=["serve-b"]))
    monkeypatch.setattr(instance.app, "_starting", True)
    publishing = asyncio.Event()

    async def never_sent(*_args: object, **_kwargs: object) -> FleetResult:
        publishing.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(bus, "publish", never_sent)
    start = asyncio.create_task(_publish_a_reload(bus))
    await asyncio.wait_for(publishing.wait(), WAIT_TIMEOUT_S)
    await cancel_and_wait(start)

    (publish,) = instance.app._startup_publishes
    await instance.app._cancel_startup_publishes()

    assert publish.cancelled()
    assert instance.app._startup_publishes == set()
