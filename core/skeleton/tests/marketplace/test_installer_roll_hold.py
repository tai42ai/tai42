"""A marketplace operation's fleet recycle roll runs with the fleet key held shared, after its changes.

The operation changes the plugins directory and the install store under the EXCLUSIVE fleet key.
A worker the roll restarts verifies its plugin environments at boot under the SHARED key, so the
roll runs once those changes are made, with the key downgraded to shared on the same session:
the restarted worker's verification takes its shared hold and reads the finished operation, while
a second operation — on another worker or on this one — is still refused until the roll ends.

An operation run under a bound (a dispatched job, an armed turn budget) hands its roll to the bus
member it acts for, which carries it out after answering. The member takes the key shared before
it answers, while the operation still holds it, and holds it until the carried roll ends, so the
key is never free while the roll runs and a second operation is refused until it ends.

The real :class:`ConfigService` pipeline and the real fleet locks run over an in-process model of
PostgreSQL's session-level advisory locks; the roll itself is the seam that, mid-roll, stands in
for the restarted worker and for the second operation.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.run_bound import bounded_run

import tai42_skeleton.app.lifecycle.carried_roll as carried_roll_module
from tai42_skeleton.app import instance
from tai42_skeleton.app.lifecycle import TaiMCPLifecycleMixin
from tai42_skeleton.app.writer_exit import WRITER_EXIT_REASON, WriterExitScope
from tai42_skeleton.config import roll_holds
from tai42_skeleton.db.lock_keys import MARKETPLACE_LOCK_KEY
from tai42_skeleton.marketplace import locks
from tai42_skeleton.marketplace.errors import UnrunRollError

from .._fakes.bus import FakeBus
from .._fakes.refused_roll_hold import refused_roll_hold
from ._roll_hold_world import RECYCLE_KEY, World, keys, relay_spec, world
from ._specs import make_resolved

# The door's edge settles the writer's exit its change owes; these tests drive the door below it.
pytestmark = pytest.mark.usefixtures("writer_exit_edge", keys.__name__, world.__name__)


class _Carrier(TaiMCPLifecycleMixin):
    """The bus member a bounded operation hands its roll to: this process's own app, carrying it on this loop.

    The process app's ``carry_roll`` and ``release_carried_roll`` are this carrier's.
    """

    def __init__(self, bus: FakeBus) -> None:
        super().__init__()
        self.preset_manager = cast("Any", type("_Presets", (), {"reconcile_bases": AsyncMock()})())
        self._bus = cast("Any", bus)
        self.bind_serving_loop()

    def _mcp_tools(self, config: Any, tools: Any) -> None:  # pragma: no cover - unused
        return None

    async def carried(self) -> None:
        await asyncio.wait_for(asyncio.gather(*self._carried_roll_tasks), timeout=WAIT_TIMEOUT_S)


@pytest.fixture
async def carrier(monkeypatch: pytest.MonkeyPatch, world: World) -> _Carrier:
    carrier = _Carrier(world.bus)
    monkeypatch.setattr(instance.build_app(), "carry_roll", carrier.carry_roll)
    monkeypatch.setattr(instance.build_app(), "release_carried_roll", carrier.release_carried_roll)
    monkeypatch.setattr(carried_roll_module, "orchestrate_recycle", world.roll)
    return carrier


async def test_a_restarted_worker_verifies_during_the_roll_and_a_second_operation_is_refused_until_it_ends(
    world: World,
) -> None:
    receipt = await world.install("NEW")

    assert world.probe.rolls == 1
    # The restarted worker read the finished install: the row was written before the roll.
    assert world.probe.verified_rows == [[(relay_spec().ref, "1.0.0")]]
    # The operation's own session held the key shared, and only shared, while it rolled.
    world.assert_every_roll_held_the_key_shared_and_refused_a_second_operation()
    # The receipt carries the roll, and the writer's own recycle is armed after its reply.
    assert world.probe.writer_self_deferred == [True]
    assert [row.name for row in receipt["reload"].recycle.rows] == ["serve-b"]
    assert receipt["reload"].self_exit_armed is True
    assert receipt["reload"].awaiting_respawn == []
    world.assert_the_key_is_free()


async def test_an_update_rolls_after_its_row_is_upserted_with_the_key_held_shared(world: World) -> None:
    await world.install("NEW")
    newer = relay_spec("1.1.0")
    world.registry.resolved = make_resolved(newer)

    receipt = await world.installer.update(newer.ref, env={RECYCLE_KEY: "NEWER"})

    assert world.config_store.env[RECYCLE_KEY] == "NEWER"
    assert world.probe.rolls == 2
    # The worker the update's roll restarts reads the upgraded row.
    assert world.probe.verified_rows[-1] == [(newer.ref, "1.1.0")]
    world.assert_every_roll_held_the_key_shared_and_refused_a_second_operation()
    assert world.probe.writer_self_deferred == [True, True]
    assert receipt["reload"].self_exit_armed is True
    world.assert_the_key_is_free()


def _fail_the_writer_s_next_reload(world: World) -> None:
    """The writer's next reload raises, its change landed; every later one reports."""
    report = world.bindings.report

    def failing_report(name: str) -> dict[str, Any]:
        if name == "serve-writer":
            world.bindings.report = report  # type: ignore[method-assign]
            raise RuntimeError("reload failed")
        return report(name)

    world.bindings.report = failing_report  # type: ignore[method-assign]


async def test_a_failed_install_whose_undo_moved_a_sibling_s_key_rolls_once_with_no_writer_exit(
    world: World,
) -> None:
    _fail_the_writer_s_next_reload(world)
    # The sibling still runs on a value the undo does not put back.
    world.bindings.bound["serve-b"] = "EARLIER"

    with pytest.raises(RuntimeError, match="reload failed"):
        await world.install("NEW")

    # The forward change and the unwind's revert both landed; one roll covers them.
    assert world.config_store.env[RECYCLE_KEY] == "OLD"
    assert world.probe.rolls == 1
    assert world.probe.writer_self_deferred == [False]
    # The restarted worker reads the unwound store: no row.
    assert world.probe.verified_rows == [[]]
    world.assert_every_roll_held_the_key_shared_and_refused_a_second_operation()
    world.assert_the_key_is_free()


async def test_a_failed_install_whose_undo_put_every_setting_back_rolls_no_recycle(world: World) -> None:
    _fail_the_writer_s_next_reload(world)

    with pytest.raises(RuntimeError, match="reload failed"):
        await world.install("NEW")

    # Every worker confirmed the unwind's reload with no recycle-class key off its bound value.
    assert world.config_store.env[RECYCLE_KEY] == "OLD"
    assert world.probe.rolls == 0
    world.assert_the_key_is_free()


async def test_a_bounded_install_hands_its_roll_off_and_the_carrier_holds_the_key_shared_until_the_roll_ends(
    world: World, carrier: _Carrier, writer_exit_edge: WriterExitScope
) -> None:
    world.roll_gate = asyncio.Event()

    # The door's edge answers the operation and settles the exit hold its change took.
    async with bounded_run(60):
        receipt = await world.install("NEW")
        await writer_exit_edge.settle()

    # The operation answered with its roll handed to its member, which has not rolled yet.
    assert receipt["reload"].roll_deferred_to == "serve-writer"
    assert world.probe.rolls == 0
    # The operation's own hold is gone; the carrier's shared hold keeps a second operation out.
    assert world.keys.holders(MARKETPLACE_LOCK_KEY)["exclusive"] == []
    assert len(world.keys.holders(MARKETPLACE_LOCK_KEY)["shared"]) == 1
    await world.assert_a_second_operation_is_refused()

    world.roll_gate.set()
    await carrier.carried()

    assert world.probe.rolls == 1
    # The restarted worker verified the finished install while the carrier held the key shared.
    assert world.probe.verified_rows == [[(relay_spec().ref, "1.0.0")]]
    world.assert_every_roll_held_the_key_shared_and_refused_a_second_operation()
    assert world.probe.writer_self_deferred == [True]
    # The converged roll owes the writer's own restart: the carrier departs last.
    assert world.bus.exit_requests == [WRITER_EXIT_REASON]
    world.assert_the_key_is_free()


async def test_a_bounded_install_whose_carrier_cannot_take_the_key_raises_its_roll_unrun(
    world: World, carrier: _Carrier, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(roll_holds._HOLDS, locks.MARKETPLACE_ROLL_HOLD, refused_roll_hold)

    async with bounded_run(60):
        with pytest.raises(UnrunRollError, match="did not complete"):
            await world.install("NEW")

    assert world.probe.rolls == 0
    assert carrier._carried_roll_tasks == set()
    world.assert_the_key_is_free()
