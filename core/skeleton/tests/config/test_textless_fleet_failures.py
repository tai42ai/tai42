"""A fleet publish, an apply or a roll whose failure gives no text: the report names the failure's type alone."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_kit.process_lock import ProcessLock

from tai42_skeleton.app.bus import FleetResult, LocalApplyResult, OpOutcome, WorkerIdentity
from tai42_skeleton.app.bus.models import RedisConnectionError
from tai42_skeleton.app.bus.ops import ReloadConfig
from tai42_skeleton.app.bus.replies import _Collection, _ReplyLink
from tai42_skeleton.app.bus.worker_bus import WorkerBus
from tai42_skeleton.app.bus_settings import BusSettings
from tai42_skeleton.app.lifecycle.bus_subscription import BusSubscriptionMixin
from tai42_skeleton.app.recycle import RecycleError, RecycleReport, WorkerKind, _census
from tai42_skeleton.config import roll_handoff
from tai42_skeleton.config.recycle_roll import RollFailedError
from tai42_skeleton.config.service.broadcast import _noting_roll_failure
from tai42_skeleton.config.service.exclusion import write_exclusion
from tai42_skeleton.operations._broadcast import FleetBroadcastError

from .._textless_errors import textless_errors
from .._worker_bus import enable_bus
from .fake_pipeline import FakeConfigStore, FakeReloadAdmin, RecordingBus, _service


def _raising(error: BaseException) -> Any:
    async def raises(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raises


def _bus() -> WorkerBus:
    bus = WorkerBus(BusSettings(), kind=WorkerKind.serve, exit_drain=lambda: None)
    bus._identity = WorkerIdentity(name="serve-a", kind=WorkerKind.serve, pid=1, generation=1)
    return bus


async def test_a_publish_the_transport_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    bus = _bus()
    monkeypatch.setattr(bus, "_broadcast", _raising(RedisConnectionError()))
    report = await bus.publish(ReloadConfig(op="reload_config"), None, LocalApplyResult(outcome=OpOutcome.applied))
    assert (report.reachable, report.error) == (False, "ConnectionError")


async def test_a_reply_s_collection_the_transport_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    collection = _Collection()
    pubsub = SimpleNamespace(get_message=_raising(RedisConnectionError()))
    poll = await _bus()._receive(pubsub, _ReplyLink(), {}, "op-1", "reload_config", collection, 0.1)
    assert (poll, collection.transport_error) == ("broken", "ConnectionError")


@textless_errors
async def test_an_op_s_apply_that_raises(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    enable_bus(monkeypatch)
    sent: list[dict[str, Any]] = []

    async def reply(r: Any, channel: str, frame: dict[str, Any]) -> None:
        sent.append(frame)

    async def stamped(*args: Any) -> None:
        return None

    bus = _bus()
    monkeypatch.setattr(bus, "_reply", reply)
    monkeypatch.setattr(bus, "_stamp_last_op", stamped)
    await bus._apply_op_and_reply(cast(Any, None), _raising(error), {"op": "x"}, {}, "replies", failure_payload=None)
    assert [frame.get("error") for frame in sent] == [None, type(error).__name__]


@textless_errors
async def test_an_announcement_that_raises(error: Exception) -> None:
    app = cast(Any, SimpleNamespace(_bus=SimpleNamespace(publish=_raising(error))))
    report = await BusSubscriptionMixin._announce_deployment_keys(app)
    assert (report.reachable, report.error) == (False, type(error).__name__)


async def test_a_roll_s_census_the_transport_fails() -> None:
    report = RecycleReport()
    bus = cast(Any, SimpleNamespace(census=_raising(RedisConnectionError())))
    with pytest.raises(RecycleError):
        await _census(bus, report, kind=WorkerKind.serve, target=None, phase="reading the fleet")
    assert report.stopped is not None
    assert report.stopped.detail == "bus unreachable while reading the fleet: ConnectionError"


@textless_errors
async def test_a_hand_off_and_a_release_that_raise(error: Exception) -> None:
    name = type(error).__name__
    op = cast(Any, SimpleNamespace(roll="r-1", change="the change", report=FleetResult(op="reload_config")))
    with pytest.raises(RuntimeError, match=rf"its app did not take the op: {name}\. The roll did not start"):
        await roll_handoff._carry_in_this_member(cast(Any, SimpleNamespace(carry_roll=_raising(error))), op, "serve-a")
    bus = cast(Any, SimpleNamespace(publish=_raising(error)))
    bound = cast(Any, SimpleNamespace(seconds_left=lambda: 60))
    member = WorkerIdentity(name="serve-a", kind=WorkerKind.serve, pid=1, generation=1)
    assert await roll_handoff._release_answer(bus, member, op, bound) == f"the bus failed: {name}"


@textless_errors
def test_a_roll_s_error_reads_its_failure_by_its_type(error: Exception) -> None:
    assert str(RollFailedError(error, cast(Any, None))) == type(error).__name__


@textless_errors
def test_a_report_s_note_of_the_roll_that_failed(error: Exception) -> None:
    report = _noting_roll_failure(FleetResult(op="reload_config"), error, change="the change")
    assert report.error == f"the recycle roll the change owes failed: {type(error).__name__}"


@textless_errors
async def test_a_broadcast_and_a_reload_that_raise(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    enable_bus(monkeypatch)
    bus = RecordingBus(publish_error=error)
    service, _, _ = _service(FakeConfigStore(manifest={"mcp": []}), admin=FakeReloadAdmin(raise_reload=error), bus=bus)
    with pytest.raises(FleetBroadcastError) as raised:
        await service.apply_change(
            lambda document: document.update(mcp=[{"title": "s", "config": {"url": "http://x"}}])
        )
    name = type(error).__name__
    assert (raised.value.report.error or "").startswith(f"{name} (local reload also failed: {name})")
    assert raised.value.local is not None
    assert raised.value.local.error == name


@textless_errors
async def test_a_profile_s_broadcast_that_raises(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    enable_bus(monkeypatch)
    service, _, bus = _service(FakeConfigStore(manifest={"mcp": []}), bus=RecordingBus(publish_error=error))
    with pytest.raises(FleetBroadcastError) as raised:
        await service._broadcast_profile_reload({}, bus.member_identity, {}, swapped=True)
    assert (raised.value.report.error or "").startswith(type(error).__name__)
    assert not (raised.value.report.error or "").startswith(f"{type(error).__name__}:")


@textless_errors
async def test_a_write_exclusion_s_release_that_raises(error: Exception) -> None:
    @contextmanager
    def span() -> Iterator[None]:
        yield
        raise error

    async with write_exclusion(ProcessLock(), span()) as held:
        pass
    assert (held.release_error or "").endswith(f": {type(error).__name__}")
