"""The recovery: each case one act, returned and logged, and what moved since its rows were read left alone."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any, cast

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    SandboxActsFailedError,
    SandboxDurability,
    SandboxError,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import ListedCompute, ListedEnvironment, ProviderObject, ProviderRef
from tai42_kit.sandbox.claims import Claim, ClaimLostError
from tai42_kit.sandbox.conformance_harness import raising, with_permissive_policy, wrapped_primitive
from tai42_kit.sandbox.ledger import LapsedTakeOutcome, SessionRow
from tai42_kit.time_testing import park_until, wait_reached

from .fakes import FakeSandbox, session_spec
from .ledger_cases import a_creating_row

# The silence bound of a claim a test leaves to lapse, and a wait past it.
_SHORT_SECONDS = 0.05
_PAST_SHORT_SECONDS = 0.15

_DURABILITIES: tuple[SandboxDurability, ...] = ("persistent", "ephemeral")

type _Primitive = Callable[..., Awaitable[Any]]


def _spec(key: str, durability: str = "persistent") -> SandboxSessionSpec:
    return session_spec(workspace_key=key, durability=durability)


def _sandbox() -> FakeSandbox:
    return with_permissive_policy(FakeSandbox())


def _compute(
    compute_id: str, key: str, row_id: str | None, durability: SandboxDurability = "persistent"
) -> ListedCompute:
    return ListedCompute(workspace_key=key, durability=durability, row_id=row_id, provider_ref={"id": compute_id})


def _named(compute: ListedCompute) -> str:
    return f"the compute {json.dumps(compute.provider_ref)} on workspace {compute.workspace_key}"


async def _row(sandbox: FakeSandbox, row_id: str) -> SessionRow | None:
    return await sandbox.session_ledger.read_row(row_id)


async def _kept(sandbox: FakeSandbox, key: str) -> bool:
    async with sandbox._store.client() as redis:
        return bool(await cast("Any", redis.exists(sandbox._store.key("kept", key))))


async def _slept(sandbox: FakeSandbox, key: str) -> SessionRow:
    """A session of ``key`` whose compute ended and whose row is ``asleep``."""
    session = await sandbox.create_session(_spec(key))
    [own] = sandbox.objects_of(key)
    await sandbox._destroy_compute(own.provider_ref)
    await sandbox.session_ledger.write_asleep(await sandbox.read_session(session.id), cause="sleep")
    row = await _row(sandbox, session.id)
    assert row is not None
    return row


async def _lapsed_create(sandbox: FakeSandbox, key: str, durability: SandboxDurability = "persistent") -> SessionRow:
    """The ``creating`` row of a create that stopped renewing its claim."""
    row = a_creating_row(key, durability=durability)
    await sandbox.session_ledger.take_for_create(row, Claim.new(_SHORT_SECONDS))
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    return row


def _around_the_listing(
    *, before: Callable[[], Awaitable[object]] | None = None, after: Callable[[], Awaitable[object]] | None = None
) -> Callable[[_Primitive], _Primitive]:
    """Run ``before`` and ``after`` around a recovery's listing, which follows its read of the rows."""

    def _wrap(original: _Primitive) -> _Primitive:
        async def _list() -> Any:
            if before is not None:
                await before()
            listed = await original()
            if after is not None:
                await after()
            return listed

        return _list

    return _wrap


def _refusing_to_end(compute_id: str, failure: Exception) -> Callable[[_Primitive], _Primitive]:
    def _wrap(original: _Primitive) -> _Primitive:
        async def _destroy(provider_ref: ProviderRef) -> bool:
            if provider_ref["id"] == compute_id:
                raise failure
            return await original(provider_ref)

        return _destroy

    return _wrap


@contextlib.asynccontextmanager
async def _create_in_flight(sandbox: FakeSandbox, spec: SandboxSessionSpec) -> AsyncIterator[asyncio.Event]:
    """A create on another worker whose compute is up and whose row is ``creating``, until the event is set."""
    creator = with_permissive_policy(sandbox.peer())
    made, may_finish = asyncio.Event(), asyncio.Event()

    def held(original: _Primitive) -> _Primitive:
        async def _materialise(*args: Any) -> None:
            made.set()
            await park_until(may_finish)
            await original(*args)

        return _materialise

    with wrapped_primitive(creator, "_materialise_environment", held):
        creating = asyncio.create_task(creator.create_session(spec))
        await wait_reached(made, "the create's compute")
        yield may_finish
        may_finish.set()
        session = await creating
    assert (await session.info()).state == "running"
    assert sandbox.objects_of(str(spec.workspace_key))


# -- the rows ----------------------------------------------------------------


@pytest.mark.parametrize("durability", _DURABILITIES)
async def test_a_running_row_with_its_compute_is_left_alone(durability: str) -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("live", durability))
    before = await _row(sandbox, session.id)

    assert await sandbox.recover_orphans() == []

    assert await _row(sandbox, session.id) == before
    assert sandbox.objects_of("live")


async def test_an_asleep_row_with_no_compute_is_left_alone() -> None:
    sandbox = _sandbox()
    slept = await _slept(sandbox, "slept")

    assert await sandbox.recover_orphans() == []
    assert await _row(sandbox, slept.id) == slept


async def test_a_persistent_running_row_with_no_compute_is_slept_recovered_with_its_finding() -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("lost"))
    sandbox.objects.clear()

    acts = await sandbox.recover_orphans()

    finding = f"the provider lists no compute for the running row {session.id} on workspace lost"
    assert acts == [f"{finding}: slept it, its disks kept"]
    row = await _row(sandbox, session.id)
    assert row is not None
    assert (row.state, row.state_cause, row.state_detail) == ("asleep", "recovered", finding)
    assert not await _kept(sandbox, "lost")
    assert await sandbox.recover_orphans() == []


async def test_an_ephemeral_running_row_with_no_compute_is_removed() -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("lost", "ephemeral"))
    sandbox.objects.clear()

    acts = await sandbox.recover_orphans()

    assert acts == [
        f"the provider lists no compute for the running row {session.id} on workspace lost: removed it, its one disk "
        "gone with its compute"
    ]
    assert await sandbox.session_ledger.read_workspace_row("lost") is None
    assert await sandbox.session_ledger.list_rows() == []
    assert not await _kept(sandbox, "lost")


@pytest.mark.parametrize("durability", _DURABILITIES)
async def test_a_row_whose_compute_a_verb_ended_and_never_wrote_is_lost_once_its_mark_passed(
    durability: SandboxDurability, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("unfinished", durability))
    for write in ("write_asleep", "remove_ended"):
        monkeypatch.setattr(sandbox.session_ledger, write, _failing(SandboxError("the worker died")))
    with pytest.raises(SandboxError, match="the worker died"):
        await (session.destroy() if durability == "ephemeral" else sandbox.sleep_session(session.id))
    monkeypatch.undo()
    assert sandbox.objects_of("unfinished") == []
    left = await _row(sandbox, session.id)

    assert await sandbox.recover_orphans() == []
    assert left is not None
    assert left.state == "running"
    assert await _row(sandbox, session.id) == left

    async with sandbox._store.client() as redis:
        await cast("Any", redis.hset(sandbox._store.key("session", session.id), "ending_until", "0"))
    [act] = await sandbox.recover_orphans()
    assert act.startswith(f"the provider lists no compute for the running row {session.id} on workspace unfinished")
    after = await _row(sandbox, session.id)
    assert (None if after is None else after.state_cause) == ("recovered" if durability == "persistent" else None)


def _failing(failure: Exception) -> _Primitive:
    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    return _raise


async def test_a_running_row_whose_key_lists_only_a_compute_of_no_row_has_lost_its_own() -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("lost"))
    sandbox.objects.clear()
    stray = _compute("stray", "lost", "a-row-gone")
    sandbox.orphans.append(stray)

    acts = await sandbox.recover_orphans()

    assert acts == [
        f"the provider lists no compute for the running row {session.id} on workspace lost: slept it, its disks kept",
        f"ended {_named(stray)} with its disks kept, whose row a-row-gone is gone",
    ]


async def test_a_create_in_flight_is_left_alone_with_its_compute() -> None:
    sandbox = _sandbox()
    async with _create_in_flight(sandbox, _spec("in-flight")):
        assert await sandbox.recover_orphans() == []


@pytest.mark.parametrize("durability", _DURABILITIES)
async def test_a_lapsed_creating_row_is_removed_and_its_compute_ended(durability: SandboxDurability) -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed", durability)
    compute = _compute("half-made", "lapsed", row.id, durability)
    sandbox.orphans.append(compute)

    acts = await sandbox.recover_orphans()

    disks = " with its disks kept" if durability == "persistent" else ""
    assert acts == [
        f"removed the creating row {row.id} on workspace lapsed whose claim lapsed, ended {_named(compute)}{disks}"
    ]
    assert sandbox.acts == [("destroy compute", "half-made")]
    assert sandbox.orphans == []
    assert await sandbox.session_ledger.list_rows() == []
    assert await sandbox.session_ledger.read_workspace_row("lapsed") is None


async def test_a_lapsed_create_s_compute_another_worker_ended_since_the_listing_is_not_told_as_ended() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    sandbox.orphans.append(_compute("half-made", "lapsed", row.id))

    async def ended_elsewhere() -> None:
        sandbox.orphans.clear()

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(after=ended_elsewhere)):
        assert await sandbox.recover_orphans() == [
            f"removed the creating row {row.id} on workspace lapsed whose claim lapsed"
        ]


async def test_a_lapsed_creating_row_with_no_compute_is_removed() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")

    assert await sandbox.recover_orphans() == [
        f"removed the creating row {row.id} on workspace lapsed whose claim lapsed"
    ]
    assert await sandbox.session_ledger.list_rows() == []


async def test_a_lapsed_first_create_that_recorded_no_disks_leaves_none_recorded() -> None:
    sandbox = _sandbox()
    await _lapsed_create(sandbox, "first")

    await sandbox.recover_orphans()

    assert not await _kept(sandbox, "first")


async def test_a_lapsed_wake_leaves_its_disks_recorded_for_the_next_create() -> None:
    sandbox = _sandbox()
    await _slept(sandbox, "woken")
    await _lapsed_create(sandbox, "woken")

    await sandbox.recover_orphans()

    assert await _kept(sandbox, "woken")
    again = await sandbox.create_session(_spec("woken"))
    assert (await again.info()).state == "running"


async def test_a_lapsed_creating_row_whose_compute_does_not_end_is_removed_and_the_next_recovery_ends_the_compute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    sandbox.orphans += [_compute("stuck", "lapsed", row.id), _compute("second", "lapsed", row.id)]
    failure = SandboxError("engine refused")

    with (
        caplog.at_level(logging.WARNING),
        wrapped_primitive(sandbox, "_destroy_compute", _refusing_to_end("stuck", failure)),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.recover_orphans()

    assert raised.value.subgroup(lambda error: error is failure) is not None
    assert [compute.provider_ref["id"] for compute in sandbox.orphans] == ["stuck"]
    assert await sandbox.session_ledger.list_rows() == []
    assert (
        f"removed the creating row {row.id} on workspace lapsed whose claim lapsed, the end of its computes not "
        "finished" in caplog.text
    )
    assert await sandbox.recover_orphans() == [
        f"ended {_named(_compute('stuck', 'lapsed', row.id))} with its disks kept, whose row {row.id} is gone"
    ]


async def test_a_recovery_cancelled_while_it_ends_a_lapsed_create_s_compute_removes_the_row() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    sandbox.orphans.append(_compute("slow", "lapsed", row.id))
    ending = asyncio.Event()

    def parked(_original: _Primitive) -> _Primitive:
        async def _destroy(_provider_ref: ProviderRef) -> bool:
            ending.set()
            await park_until(asyncio.Event())
            return True

        return _destroy

    with wrapped_primitive(sandbox, "_destroy_compute", parked):
        recovery = asyncio.create_task(sandbox.recover_orphans())
        await wait_reached(ending, "the end of the compute")
        recovery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recovery

    assert await sandbox.session_ledger.list_rows() == []


async def test_a_recovery_whose_claim_on_a_lapsed_create_is_lost_leaves_the_row_to_its_new_holder() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    sandbox.orphans.append(_compute("own", "lapsed", row.id))
    taker = Claim.new(60)

    def taken_meanwhile(original: _Primitive) -> _Primitive:
        async def _destroy(provider_ref: ProviderRef) -> bool:
            async with sandbox._store.client() as redis:
                await cast("Any", redis.hset(sandbox._store.key("session", row.id), "claim_until", "0"))
            assert await sandbox.session_ledger.take_lapsed_create(row.id, taker) is LapsedTakeOutcome.TAKEN
            return await original(provider_ref)

        return _destroy

    with (
        wrapped_primitive(sandbox, "_destroy_compute", taken_meanwhile),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.recover_orphans()

    assert [type(error) for error in raised.value.exceptions] == [ClaimLostError]
    held = await _row(sandbox, row.id)
    assert held is not None
    assert (held.state, held.claim) == ("creating", taker.token)


async def test_a_row_slept_and_woken_after_the_rows_were_read_is_left_alone() -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(_spec("woken"))

    async def sleep() -> None:
        sandbox.clock += timedelta(seconds=1)
        [own] = sandbox.objects_of("woken")
        await sandbox._destroy_compute(own.provider_ref)
        await sandbox.session_ledger.write_asleep(await sandbox.read_session(session.id), cause="sleep")

    async def wake() -> None:
        sandbox.clock += timedelta(seconds=1)
        await sandbox.create_session(_spec("woken"))

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=sleep, after=wake)):
        assert await sandbox.recover_orphans() == []

    row = await _row(sandbox, session.id)
    assert row is not None
    assert (row.state, row.state_cause) == ("running", None)
    assert sandbox.objects_of("woken")


# -- the computes ------------------------------------------------------------


@pytest.mark.parametrize("durability", _DURABILITIES)
async def test_a_compute_whose_row_is_gone_is_ended(durability: SandboxDurability) -> None:
    sandbox = _sandbox()
    stray = _compute("stray", "ws", "a-row-gone", durability)
    sandbox.orphans.append(stray)

    disks = " with its disks kept" if durability == "persistent" else ""
    assert await sandbox.recover_orphans() == [f"ended {_named(stray)}{disks}, whose row a-row-gone is gone"]
    assert sandbox.acts == [("destroy compute", "stray")]
    assert await sandbox.recover_orphans() == []


async def test_a_compute_naming_an_asleep_row_is_ended_and_the_row_left_asleep() -> None:
    sandbox = _sandbox()
    slept = await _slept(sandbox, "left")
    disks = [dict(disk) for disk in sandbox.disks_of("left")]
    left = _compute("left-up", "left", slept.id)
    sandbox.orphans.append(left)

    assert await sandbox.recover_orphans() == [
        f"ended {_named(left)} with its disks kept, whose row {slept.id} is asleep"
    ]
    assert await _row(sandbox, slept.id) == slept
    assert list(sandbox.disks_of("left")) == disks


async def _no_row(_sandbox: FakeSandbox, _key: str) -> None:
    return


async def _running_row(sandbox: FakeSandbox, key: str) -> None:
    await sandbox.create_session(_spec(key))


async def _asleep_row(sandbox: FakeSandbox, key: str) -> None:
    await _slept(sandbox, key)


@pytest.mark.parametrize("rows_of", [_no_row, _running_row, _asleep_row])
async def test_an_object_beside_a_compute_is_ended_where_no_create_holds_its_key(
    rows_of: Callable[[FakeSandbox, str], Awaitable[None]],
) -> None:
    sandbox = _sandbox()
    await rows_of(sandbox, "ws")
    rows, computes = await sandbox.session_ledger.list_rows(), sandbox.objects_of("ws")
    beside = _compute("beside", "ws", None)
    sandbox.orphans.append(beside)

    assert await sandbox.recover_orphans() == [
        f"ended {_named(beside)} with its disks kept, which names no row and whose key no create holds"
    ]
    assert sandbox.orphans == []
    assert (await sandbox.session_ledger.list_rows(), sandbox.objects_of("ws")) == (rows, computes)


async def test_an_object_beside_a_compute_of_a_create_in_flight_is_left_alone() -> None:
    sandbox = _sandbox()
    beside = _compute("beside", "in-flight", None)
    sandbox.orphans.append(beside)
    async with _create_in_flight(sandbox, _spec("in-flight")):
        assert await sandbox.recover_orphans() == []
        assert sandbox.orphans == [beside]


@pytest.mark.parametrize("durability", _DURABILITIES)
async def test_a_session_created_after_the_rows_were_read_is_left_alone(durability: str) -> None:
    sandbox = _sandbox()

    async def create() -> None:
        await sandbox.create_session(_spec("new", durability))

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=create)):
        assert await sandbox.recover_orphans() == []

    [row] = await sandbox.session_ledger.list_rows()
    assert row.state == "running"
    assert sandbox.objects_of("new")


async def test_a_create_begun_after_the_rows_were_read_is_left_alone_with_the_object_beside_it() -> None:
    sandbox = _sandbox()
    beside = _compute("beside", "new", None)
    sandbox.orphans.append(beside)
    async with contextlib.AsyncExitStack() as creates:

        async def begin() -> None:
            await creates.enter_async_context(_create_in_flight(sandbox, _spec("new")))

        with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=begin)):
            assert await sandbox.recover_orphans() == []
        assert sandbox.orphans == [beside]


async def test_a_wake_begun_after_the_rows_were_read_is_left_alone() -> None:
    sandbox = _sandbox()
    await _slept(sandbox, "waking")
    async with contextlib.AsyncExitStack() as creates:

        async def begin() -> None:
            await creates.enter_async_context(_create_in_flight(sandbox, _spec("waking")))

        with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=begin)):
            assert await sandbox.recover_orphans() == []


async def test_a_compute_another_worker_ended_since_the_listing_is_no_act() -> None:
    sandbox = _sandbox()
    sandbox.orphans.append(_compute("stray", "ws", "a-row-gone"))

    async def ended_elsewhere() -> None:
        sandbox.orphans.clear()

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(after=ended_elsewhere)):
        assert await sandbox.recover_orphans() == []


# -- the environments --------------------------------------------------------


def _environment(tag: str) -> PreparedEnvironment:
    return PreparedEnvironment(image=f"img:{tag}", home_path="/home/user")


def _removed(cache_key: str) -> str:
    return f"removed the prepared environment {cache_key}, which no prepare holds and no ready row names"


async def test_a_ready_environment_is_left_alone() -> None:
    sandbox = _sandbox()
    ref = await sandbox.prepare_environment(_environment("a"))

    assert await sandbox.recover_orphans() == []
    assert await sandbox.list_prepared_environments() == [ref]
    assert ref.cache_key in sandbox.prepared


@pytest.mark.parametrize("with_object", [True, False])
async def test_an_environment_whose_prepare_s_claim_lapsed_is_removed_with_its_row(with_object: bool) -> None:
    sandbox = _sandbox()
    await sandbox.environment_ledger.take_free("env-key", Claim.new(_SHORT_SECONDS))
    if with_object:
        sandbox.prepared["env-key"] = "half-made"
    await asyncio.sleep(_PAST_SHORT_SECONDS)

    assert await sandbox.recover_orphans() == [_removed("env-key")]
    assert sandbox.prepared == {}
    assert await sandbox.environment_ledger.list_rows() == []


async def test_an_environment_a_prepare_holds_is_left_alone() -> None:
    sandbox = _sandbox()
    claim = Claim.new(60)
    await sandbox.environment_ledger.take_free("env-key", claim)
    sandbox.prepared["env-key"] = "coming"

    assert await sandbox.recover_orphans() == []
    [row] = await sandbox.environment_ledger.list_rows()
    assert (row.state, row.claim) == ("preparing", claim.token)
    assert sandbox.prepared == {"env-key": "coming"}


async def test_an_environment_with_no_row_is_removed_once_whatever_objects_list_it() -> None:
    sandbox = _sandbox()
    sandbox.prepared["env-key"] = "stray"
    removals: list[str] = []

    def listed_twice(original: _Primitive) -> _Primitive:
        async def _list() -> list[ProviderObject]:
            return [*await original(), ListedEnvironment(cache_key="env-key")]

        return _list

    def counted(original: _Primitive) -> _Primitive:
        async def _remove(cache_key: str) -> None:
            removals.append(cache_key)
            await original(cache_key)

        return _remove

    with (
        wrapped_primitive(sandbox, "_list_objects", listed_twice),
        wrapped_primitive(sandbox, "_remove_environment", counted),
    ):
        assert await sandbox.recover_orphans() == [_removed("env-key")]

    assert removals == ["env-key"]
    assert sandbox.prepared == {}
    assert await sandbox.environment_ledger.list_rows() == []


async def test_an_environment_prepared_after_the_rows_were_read_is_left_alone() -> None:
    sandbox = _sandbox()

    async def prepare() -> None:
        await sandbox.prepare_environment(_environment("new"))

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=prepare)):
        assert await sandbox.recover_orphans() == []

    [ref] = await sandbox.list_prepared_environments()
    assert sandbox.prepared == {ref.cache_key: ref.ref}


async def test_an_environment_whose_prepare_began_after_the_rows_were_read_is_left_alone() -> None:
    sandbox = _sandbox()
    claim = Claim.new(60)

    async def begin() -> None:
        await sandbox.environment_ledger.take_free("env-key", claim)
        sandbox.prepared["env-key"] = "coming"

    with wrapped_primitive(sandbox, "_list_objects", _around_the_listing(before=begin)):
        assert await sandbox.recover_orphans() == []

    assert sandbox.prepared == {"env-key": "coming"}
    assert await sandbox.environment_ledger.renew("env-key", claim)


async def test_an_environment_whose_removal_raises_loses_its_row_and_the_next_recovery_removes_it() -> None:
    sandbox = _sandbox()
    sandbox.prepared["env-key"] = "stray"
    failure = SandboxError("removal failed")

    with (
        wrapped_primitive(sandbox, "_remove_environment", raising(failure)),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.recover_orphans()

    assert raised.value.exceptions == (failure,)
    assert await sandbox.environment_ledger.list_rows() == []
    assert await sandbox.recover_orphans() == [_removed("env-key")]


# -- the recovery as a whole ------------------------------------------------


async def test_an_ending_that_raises_is_raised_once_every_other_case_is_done() -> None:
    sandbox = _sandbox()
    lost = await sandbox.create_session(_spec("lost"))
    sandbox.objects.clear()
    good = _compute("good", "good", "gone-too")
    sandbox.orphans += [_compute("bad", "bad", "a-row-gone"), good]
    sandbox.prepared["env-key"] = "stray"
    failure = SandboxError("engine refused")

    with (
        wrapped_primitive(sandbox, "_destroy_compute", _refusing_to_end("bad", failure)),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.recover_orphans()

    assert raised.value.exceptions == (failure,)
    assert failure.__notes__ == ['the act that failed: the end of the compute {"id": "bad"} on workspace bad']
    assert raised.value.__notes__ == [
        f"made: the provider lists no compute for the running row {lost.id} on workspace lost: slept it, its disks "
        "kept",
        f"made: ended {_named(good)} with its disks kept, whose row gone-too is gone",
        f"made: {_removed('env-key')}",
    ]
    assert [compute.provider_ref["id"] for compute in sandbox.orphans] == ["bad"]


async def test_each_act_is_logged_at_warning_as_it_is_returned(caplog: pytest.LogCaptureFixture) -> None:
    sandbox = _sandbox()
    await sandbox.create_session(_spec("lost"))
    sandbox.objects.clear()
    sandbox.orphans.append(_compute("stray", "ws", "a-row-gone"))

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.recovery"):
        acts = await sandbox.recover_orphans()

    assert len(acts) == 2
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.WARNING, f"sandbox recovery: {act}") for act in acts
    ]


async def test_a_listing_that_raises_fails_the_recovery_with_nothing_changed() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    failure = SandboxError("the runtime does not answer")

    with wrapped_primitive(sandbox, "_list_objects", raising(failure)), pytest.raises(SandboxError) as raised:
        await sandbox.recover_orphans()

    assert raised.value is failure
    assert await _row(sandbox, row.id) is not None


async def test_two_recoveries_at_once_remove_one_lapsed_create_once() -> None:
    sandbox = _sandbox()
    row = await _lapsed_create(sandbox, "lapsed")
    sandbox.orphans.append(_compute("half-made", "lapsed", row.id))

    recoveries = await asyncio.gather(sandbox.recover_orphans(), sandbox.peer().recover_orphans())

    assert sorted(len(acts) for acts in recoveries) == [0, 1]
    assert sandbox.orphans == []
    assert await sandbox.session_ledger.list_rows() == []
