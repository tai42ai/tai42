"""The recovery's walk: each case one act under the key's hold, returned, and nothing silent."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxActsFailedError, SandboxError, SandboxSessionSpec

from tai42_kit.sandbox import LABEL_SESSION, LabelledObject
from tai42_kit.sandbox.claims import Hold, HoldKind, new_token
from tai42_kit.sandbox.conformance_harness import held_runtime, raising, with_permissive_policy, wrapped_primitive
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from .fakes import FakeSandbox, session_spec


def _spec(key: str, durability: str = "persistent") -> SandboxSessionSpec:
    return session_spec(workspace_key=key, durability=durability)


async def test_a_running_row_with_its_object_and_an_asleep_row_are_left_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    live = await sandbox.create_session(_spec("live"))
    slept = await sandbox.create_session(_spec("slept"))
    await sandbox.sleep_session(slept.id)

    assert await sandbox.recover_orphans() == []
    assert (await live.info()).state == "running"
    assert (await (await sandbox.get_session(slept.id)).info()).state_cause == "sleep"


async def test_a_persistent_running_row_with_no_object_is_slept_recovered_with_its_finding() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("lost"))
    sandbox.objects.clear()

    acts = await sandbox.recover_orphans()

    info = await (await sandbox.get_session(session.id)).info()
    finding = f"the provider lists no object for the running row {session.id} on workspace lost"
    assert (info.state, info.state_cause, info.state_detail) == ("asleep", "recovered", finding)
    assert acts == [f"{finding}: slept it, its disks kept"]
    assert sandbox.held_sessions._held.get(session.id) is None


async def test_an_ephemeral_running_row_with_no_object_is_removed() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(_spec("lost-e", "ephemeral"))
    sandbox.objects.clear()

    await sandbox.recover_orphans()

    assert await sandbox.session_ledger.read_key("lost-e") == (None, None)


async def test_a_row_held_over_work_in_flight_is_left_to_the_next_interval() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("held"))
    sandbox.objects.clear()
    row = await sandbox.session_ledger.read_row(session.id)
    assert row is not None
    act = Hold(HoldKind.ACT, new_token())
    await sandbox.session_ledger.take("held", act, timeout_ms=60_000, row=row, over=())

    assert await sandbox.recover_orphans() == []
    assert (await session.info()).state == "running"


async def test_an_object_with_no_row_is_destroyed_with_its_disks_kept() -> None:
    orphan = LabelledObject(workspace_key="stray", durability="persistent", descriptor="obj-stray")
    sandbox = FakeSandbox(orphans=[orphan])

    assert await sandbox.recover_orphans() == [
        "destroyed the object obj-stray with no row on workspace stray, disks kept"
    ]
    assert sandbox.destroyed == [("obj-stray", False)]


async def test_an_act_whose_destroy_raises_is_aborted_and_raised_with_the_others_done() -> None:
    orphans = [
        LabelledObject(workspace_key="bad", durability="ephemeral", descriptor="obj-bad"),
        LabelledObject(workspace_key="good", durability="ephemeral", descriptor="obj-good"),
    ]
    sandbox = FakeSandbox(orphans=orphans)
    failure = SandboxError("engine refused")
    original = sandbox._destroy_labelled_object

    async def destroy(obj: LabelledObject) -> bool:
        if obj.descriptor == "obj-bad":
            raise failure
        return await original(obj)

    with (
        wrapped_primitive(sandbox, "_destroy_labelled_object", lambda _original: destroy),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.recover_orphans()
    assert raised.value.exceptions == (failure,)
    assert raised.value.__notes__ == ["made: destroyed the object obj-good with no row on workspace good, disks kept"]
    assert ("obj-good", False) in sandbox.destroyed
    assert await sandbox.session_ledger.read_hold("bad") is None


async def test_a_failed_walk_act_leaves_the_key_as_its_take_found_it() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("abort"))
    sandbox.objects.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sandbox.held_sessions, "end", raising(SandboxError("end failed"))(sandbox.held_sessions.end))
        with pytest.raises(SandboxActsFailedError):
            await sandbox.recover_orphans()
    row, hold = await sandbox.session_ledger.read_key("abort")
    assert row is not None
    assert (row.state, hold) == ("running", None)
    assert session.id == row.id


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_create_that_finishes_after_the_walk_listed_its_rows_is_left_alone(durability: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    creator = with_permissive_policy(sandbox.peer())
    may_come_up = asyncio.Event()

    def held_create(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _create(*args: Any, **kwargs: Any) -> Any:
            await park_until(may_come_up)
            return await original(*args, **kwargs)

        return _create

    with wrapped_primitive(creator, "_create_session_resources", held_create):
        creating = asyncio.create_task(creator.create_session(_spec("in-flight", durability)))
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while (await sandbox.session_ledger.read_hold("in-flight")) is None:
                await asyncio.sleep(0)

        def create_done_after_listing(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            async def _list() -> Any:
                listed = await original()
                may_come_up.set()
                await creating
                return listed

            return _list

        with wrapped_primitive(sandbox, "_list_labelled_objects", create_done_after_listing):
            assert await sandbox.recover_orphans() == []
        session = await creating

    info = await session.info()
    assert (info.state, info.state_cause) == ("running", None)
    assert sandbox.objects_of("in-flight")
    assert await sandbox.recover_orphans() == []
    assert sandbox.objects_of("in-flight")


async def test_a_persistent_session_slept_and_woken_after_the_walk_listed_its_rows_is_left_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    peer = with_permissive_policy(sandbox.peer())
    session = await sandbox.create_session(_spec("woken"))

    def slept_and_woken_around_listing(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _list() -> Any:
            await sandbox.sleep_session(session.id)
            listed = await original()
            await peer.create_session(_spec("woken"))
            return listed

        return _list

    with wrapped_primitive(sandbox, "_list_labelled_objects", slept_and_woken_around_listing):
        assert await sandbox.recover_orphans() == []

    row, hold = await sandbox.session_ledger.read_key("woken")
    assert row is not None
    assert (row.id, row.state, row.state_cause, hold) == (session.id, "running", None, None)
    assert sandbox.objects_of("woken")
    assert peer.held_sessions._held.get(session.id) is not None


def _raising_after_made(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    async def _create(*args: Any, **kwargs: Any) -> Any:
        await original(*args, **kwargs)
        raise SandboxError("the start's reply was lost")

    return _create


async def _leftover_of_a_raising_create(sandbox: FakeSandbox, spec: SandboxSessionSpec) -> LabelledObject:
    """The object a create whose primitive made its compute and then raised leaves standing on ``spec``'s key."""
    key = str(spec.workspace_key)
    before = sandbox.objects_of(key)
    with wrapped_primitive(sandbox, "_create_session_resources", _raising_after_made), pytest.raises(SandboxError):
        await sandbox.create_session(spec)
    [leftover] = [obj for obj in sandbox.objects_of(key) if obj not in before]
    return leftover


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_failed_create_s_leftover_beside_its_retried_session_is_destroyed_alone(durability: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("retried", durability))
    session = await sandbox.create_session(_spec("retried", durability))
    [own] = [obj for obj in sandbox.objects_of("retried") if obj != leftover]
    assert own.descriptor == held_runtime(session).id
    destroyed_before = len(sandbox.destroyed)

    acts = await sandbox.recover_orphans()

    assert acts == [
        f"destroyed the leftover object(s) {leftover.descriptor} on workspace retried beside its running row "
        f"{session.id}, disks kept"
    ]
    assert sandbox.destroyed[destroyed_before:] == [(leftover.descriptor, False)]
    assert sandbox.objects_of("retried") == [own]
    assert (await session.info()).state == "running"
    assert (await session.exec(["true"], timeout_seconds=5)).exit_code == 0
    assert await sandbox.recover_orphans() == []


async def test_a_failed_wake_s_leftover_beside_its_retried_wake_is_destroyed_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("rewoken"))
    await sandbox.sleep_session(session.id)
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("rewoken"))
    woken = await sandbox.create_session(_spec("rewoken"))
    [own] = [obj for obj in sandbox.objects_of("rewoken") if obj != leftover]
    failed_wake, retried_wake = sandbox.created_specs[-2:]
    assert woken.id == session.id
    assert failed_wake.labels[LABEL_SESSION] == retried_wake.labels[LABEL_SESSION] == session.id
    destroyed_before = len(sandbox.destroyed)

    acts = await sandbox.recover_orphans()

    assert acts == [
        f"destroyed the leftover object(s) {leftover.descriptor} on workspace rewoken beside its running row "
        f"{session.id}, disks kept"
    ]
    assert sandbox.destroyed[destroyed_before:] == [(leftover.descriptor, False)]
    assert sandbox.objects_of("rewoken") == [own]
    assert (await woken.info()).state == "running"
    assert await sandbox.recover_orphans() == []


async def test_a_persistent_running_row_whose_object_is_gone_is_slept_and_its_key_s_leftover_destroyed() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("lost-own"))
    session = await sandbox.create_session(_spec("lost-own"))
    [own] = [obj for obj in sandbox.objects_of("lost-own") if obj != leftover]
    del sandbox.objects[own.descriptor]
    destroyed_before = len(sandbox.destroyed)

    acts = await sandbox.recover_orphans()

    finding = f"the provider lists no object for the running row {session.id} on workspace lost-own"
    assert acts == [f"{finding}: slept it, destroyed the leftover object(s) {leftover.descriptor}, its disks kept"]
    info = await (await sandbox.get_session(session.id)).info()
    assert (info.state, info.state_cause, info.state_detail) == ("asleep", "recovered", finding)
    assert (leftover.descriptor, False) in sandbox.destroyed[destroyed_before:]
    assert not sandbox.objects_of("lost-own")
    assert sandbox.held_sessions._held.get(session.id) is None
    assert await sandbox.recover_orphans() == []


async def test_an_ephemeral_running_row_whose_object_is_gone_is_removed_and_its_key_s_leftover_destroyed() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("lost-own-e", "ephemeral"))
    session = await sandbox.create_session(_spec("lost-own-e", "ephemeral"))
    [own] = [obj for obj in sandbox.objects_of("lost-own-e") if obj != leftover]
    del sandbox.objects[own.descriptor]
    destroyed_before = len(sandbox.destroyed)

    acts = await sandbox.recover_orphans()

    finding = f"the provider lists no object for the running row {session.id} on workspace lost-own-e"
    assert acts == [
        f"{finding}: removed it, destroyed the leftover object(s) {leftover.descriptor}, its one disk gone with its "
        "object"
    ]
    assert await sandbox.session_ledger.read_key("lost-own-e") == (None, None)
    assert (leftover.descriptor, False) in sandbox.destroyed[destroyed_before:]
    assert not sandbox.objects_of("lost-own-e")
    assert await sandbox.recover_orphans() == []


async def test_an_object_under_an_asleep_row_is_destroyed_with_its_disks_kept_and_the_row_left_asleep() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("left"))
    await session.put_file("kept.txt", b"kept")
    await sandbox.sleep_session(session.id)
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("left"))
    destroyed_before = len(sandbox.destroyed)

    acts = await sandbox.recover_orphans()

    assert acts == [
        f"destroyed the object(s) {leftover.descriptor} on workspace left under its asleep row {session.id}, disks kept"
    ]
    assert sandbox.destroyed[destroyed_before:] == [(leftover.descriptor, False)]
    assert not sandbox.objects_of("left")
    row, hold = await sandbox.session_ledger.read_key("left")
    assert row is not None
    assert (row.id, row.state, row.state_cause, hold) == (session.id, "asleep", "sleep", None)
    assert sandbox._persistent["left"] == {"/ws/left/kept.txt": b"kept"}
    assert await sandbox.recover_orphans() == []


async def test_an_asleep_row_whose_key_a_wake_holds_after_the_walk_listed_its_rows_is_left_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    waker = with_permissive_policy(sandbox.peer())
    slept = await sandbox.create_session(_spec("waking"))
    await sandbox.sleep_session(slept.id)
    made = asyncio.Event()
    may_finish = asyncio.Event()

    def held_after_made(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _create(*args: Any, **kwargs: Any) -> Any:
            runtime = await original(*args, **kwargs)
            made.set()
            await park_until(may_finish)
            return runtime

        return _create

    with wrapped_primitive(waker, "_create_session_resources", held_after_made):
        waking: asyncio.Task[Any] | None = None

        def wake_started_inside_listing(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            async def _list() -> Any:
                nonlocal waking
                waking = asyncio.create_task(waker.create_session(_spec("waking")))
                await park_until(made)
                return await original()

            return _list

        with wrapped_primitive(sandbox, "_list_labelled_objects", wake_started_inside_listing):
            assert await sandbox.recover_orphans() == []
        assert waking is not None
        assert sandbox.objects_of("waking")
        may_finish.set()
        woken = await waking

    info = await woken.info()
    assert (info.state, info.state_cause) == ("running", None)
    assert sandbox.objects_of("waking")
    assert await sandbox.recover_orphans() == []
    assert sandbox.objects_of("waking")


def _frozen_listing(
    listing: list[LabelledObject],
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    def _wrap(_original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _list() -> list[LabelledObject]:
            return list(listing)

        return _list

    return _wrap


async def _two_walks_over_one_listing(sandbox: FakeSandbox) -> tuple[list[str], list[str]]:
    """Two walks whose object listings were both read before either walk's acts."""
    listing = await sandbox._list_labelled_objects()
    with wrapped_primitive(sandbox, "_list_labelled_objects", _frozen_listing(listing)):
        return await sandbox.recover_orphans(), await sandbox.recover_orphans()


async def test_two_walks_whose_listings_hold_one_object_with_no_row_report_its_destroy_once() -> None:
    sandbox = FakeSandbox(orphans=[LabelledObject(workspace_key="stray", durability="persistent", descriptor="o-1")])

    first, second = await _two_walks_over_one_listing(sandbox)

    assert first == ["destroyed the object o-1 with no row on workspace stray, disks kept"]
    assert second == []


async def test_two_walks_whose_listings_hold_one_object_under_an_asleep_row_report_its_destroy_once() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("left-twice"))
    await sandbox.sleep_session(session.id)
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("left-twice"))

    first, second = await _two_walks_over_one_listing(sandbox)

    assert first == [
        f"destroyed the object(s) {leftover.descriptor} on workspace left-twice under its asleep row {session.id}, "
        "disks kept"
    ]
    assert second == []


async def test_two_walks_whose_listings_hold_one_leftover_beside_a_running_row_report_its_destroy_once() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    leftover = await _leftover_of_a_raising_create(sandbox, _spec("beside-twice"))
    session = await sandbox.create_session(_spec("beside-twice"))

    first, second = await _two_walks_over_one_listing(sandbox)

    assert first == [
        f"destroyed the leftover object(s) {leftover.descriptor} on workspace beside-twice beside its running row "
        f"{session.id}, disks kept"
    ]
    assert second == []


async def test_a_walk_names_only_the_objects_its_destroy_removed() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_spec("half-gone"))
    await sandbox.sleep_session(session.id)
    gone = await _leftover_of_a_raising_create(sandbox, _spec("half-gone"))
    standing = await _leftover_of_a_raising_create(sandbox, _spec("half-gone"))
    listing = await sandbox._list_labelled_objects()
    del sandbox.objects[gone.descriptor]

    with wrapped_primitive(sandbox, "_list_labelled_objects", _frozen_listing(listing)):
        acts = await sandbox.recover_orphans()

    assert acts == [
        f"destroyed the object(s) {standing.descriptor} on workspace half-gone under its asleep row {session.id}, "
        "disks kept"
    ]
