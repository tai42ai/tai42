"""``ManagedSandbox`` ledger, TTL, reap, and recovery bookkeeping.

Everything here is the SHIPPED base's own logic, exercised through the fake's
primitives: the durable ledger read through its reads, the ``remove_workspace``
distinction reap and destroy carry, idempotent teardown, and the acts the recovery returns.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.sandbox import (
    ExecResult,
    SandboxActsFailedError,
    SandboxError,
    SandboxRefusedError,
    SandboxSessionNotFoundError,
    SandboxSessionNotHeldError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import (
    LABEL_DURABILITY,
    LABEL_SANDBOX,
    LABEL_SESSION,
    LABEL_WORKSPACE,
    KitSandboxSession,
    LabelledObject,
    ManagedSandbox,
    ManagedSandboxSession,
)
from tai42_kit.sandbox.claims import ClaimExitUnansweredError, ClaimLostError
from tai42_kit.sandbox.conformance_harness import (
    held_runtime,
    overridden_settings,
    raising,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, wait_reached

from .fakes import FakeSandbox, FakeSandboxSession, session_spec
from .slowed_call import slowed_call


def _runtime_id(sandbox: FakeSandbox, session_id: str) -> str:
    held = sandbox.held_sessions._held.get(session_id)
    assert held is not None
    return held_runtime(held).id


async def test_create_writes_the_running_row_and_holds_its_session() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="alpha"))

    assert await sandbox.get_session(session.id) is session
    row, hold = await sandbox.session_ledger.read_key("alpha")
    assert row is not None
    assert (row.id, row.state, row.holder, hold) == (session.id, "running", "", None)


async def test_standard_labels_are_stamped_on_the_effective_spec() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="alpha", labels={"team": "x"}))

    # The provider-facing effective spec carries the reserved markers...
    labels = sandbox.created_specs[-1].labels
    assert labels[LABEL_SANDBOX] == "1"
    assert labels[LABEL_WORKSPACE] == "alpha"
    assert labels[LABEL_DURABILITY] == "ephemeral"
    assert labels[LABEL_SESSION] == session.id
    assert labels["team"] == "x"

    # ...but info().labels round-trips ONLY the consumer's labels, never the markers.
    info = await session.info()
    assert info.labels == {"team": "x"}
    # info().image surfaces the requested image reference (policy never rewrites it).
    assert info.image == "fake:image"


async def test_the_spec_a_wake_brings_up_carries_the_woken_row_s_id() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.create_session(session_spec(workspace_key="wake-label", durability="persistent"))
    await sandbox.sleep_session(first.id)

    woken = await sandbox.create_session(session_spec(workspace_key="wake-label", durability="persistent"))

    assert woken.id == first.id
    assert sandbox.created_specs[-1].labels[LABEL_SESSION] == first.id


async def test_a_consumer_label_in_the_reserved_namespace_is_rejected_loudly() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(workspace_key="alpha", labels={LABEL_SANDBOX: "spoof"}))

    # Rejected at the chokepoint, BEFORE the provider primitive runs.
    assert sandbox.created_specs == []


async def test_get_session_raises_not_found_when_absent() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.get_session("nope")


async def test_list_sessions_reports_every_live_session() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.create_session(session_spec(workspace_key="a"))
    second = await sandbox.create_session(session_spec(workspace_key="b"))

    ids = {info.id for info in await sandbox.list_sessions()}
    assert ids == {first.id, second.id}


async def test_reap_destroys_only_expired_and_returns_their_ids() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    live = await sandbox.create_session(session_spec(workspace_key="live", ttl_seconds=1000))
    stale = await sandbox.create_session(session_spec(workspace_key="stale", ttl_seconds=10))
    stale_runtime = _runtime_id(sandbox, stale.id)

    sandbox.clock += timedelta(seconds=100)
    reaped = await sandbox.reap()

    assert reaped == [stale.id]
    assert (stale_runtime, False) in sandbox.destroyed  # reap preserves the workspace
    assert await sandbox.get_session(live.id) is live
    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.get_session(stale.id)


async def test_a_reap_whose_first_end_raises_ends_every_other_expired_session_then_raises() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    for key in ("a", "b", "c"):
        await sandbox.create_session(session_spec(workspace_key=key, ttl_seconds=10))
    failing, *others = await sandbox.session_ledger.list_rows()
    failure = SandboxError("destroy failed")

    def destroy(original: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def _destroy(session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
            assert isinstance(session, FakeSandboxSession)
            if session.workspace_key == failing.workspace_key:
                raise failure
            await original(session, remove_workspace=remove_workspace)

        return _destroy

    sandbox.clock += timedelta(seconds=60)
    with (
        wrapped_primitive(sandbox, "_destroy_session_resources", destroy),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.reap()

    assert raised.value.exceptions == (failure,)
    assert failure.__notes__ == [f"the act that failed: the reap of {failing.id} on workspace {failing.workspace_key}"]
    assert raised.value.__notes__ == [f"made: {row.id}" for row in others]
    assert [row.id for row in await sandbox.session_ledger.list_rows()] == [failing.id]
    assert [obj.workspace_key for obj in sandbox.objects.values()] == [failing.workspace_key]


async def test_reap_preserves_a_persistent_workspace() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.create_session(session_spec(workspace_key="keep", durability="persistent", ttl_seconds=1))
    await first.put_file("data.txt", b"kept")

    sandbox.clock += timedelta(seconds=10)
    await sandbox.reap()

    second = await sandbox.create_session(session_spec(workspace_key="keep", durability="persistent"))
    assert await second.get_file("data.txt") == b"kept"


async def test_destroy_session_removes_the_workspace_and_is_idempotent() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="gone", durability="persistent"))
    await session.put_file("data.txt", b"bytes")
    runtime = _runtime_id(sandbox, session.id)

    await sandbox.destroy_session(session.id)
    assert (runtime, True) in sandbox.destroyed
    assert await sandbox.session_ledger.read_key("gone") == (None, None)

    # Idempotent on an already-gone session: no raise, no second teardown.
    await sandbox.destroy_session(session.id)
    assert sandbox.destroyed.count((runtime, True)) == 1

    replacement = await sandbox.create_session(session_spec(workspace_key="gone", durability="persistent"))
    with pytest.raises(SandboxError):
        await replacement.get_file("data.txt")


async def test_recover_orphans_returns_each_act() -> None:
    orphans = [
        LabelledObject(workspace_key="orphan-a", durability="ephemeral", descriptor="obj-a"),
        LabelledObject(workspace_key="orphan-b", durability="persistent", descriptor="obj-b"),
    ]
    sandbox = FakeSandbox(orphans=orphans)
    recovered = await sandbox.recover_orphans()

    assert recovered == [
        "destroyed the object obj-a with no row on workspace orphan-a, disks kept",
        "destroyed the object obj-b with no row on workspace orphan-b, disks kept",
    ]
    assert sandbox.orphans == []


async def test_recover_orphans_returns_no_act_when_none_remain() -> None:
    assert await FakeSandbox().recover_orphans() == []


async def test_the_default_clock_tracks_wall_time() -> None:
    # The fake overrides the clock; the shipped base reads real UTC time. A create
    # with the real clock stamps expires_at at ttl seconds past a near-now instant.
    class _WallClockSandbox(FakeSandbox):
        def _now(self) -> datetime:
            return ManagedSandbox._now(self)

    sandbox = with_permissive_policy(_WallClockSandbox())
    before = datetime.now(UTC)
    session = await sandbox.create_session(session_spec(ttl_seconds=300))
    info = await session.info()
    assert before <= info.created_at <= datetime.now(UTC)
    assert info.expires_at == info.created_at + timedelta(seconds=300)


async def _with_unkillable_exec(sandbox: FakeSandbox, monkeypatch: pytest.MonkeyPatch, key: str) -> KitSandboxSession:
    session = await sandbox.create_session(session_spec(workspace_key=key, durability="persistent"))
    handle = await session.exec_start(["cat"], timeout_seconds=60)
    monkeypatch.setattr(handle, "kill", raising(SandboxError("kill refused"))(handle.kill))
    return session


async def _destroy(sandbox: FakeSandbox, session: KitSandboxSession) -> None:
    await sandbox.destroy_session(session.id)


async def _reap(sandbox: FakeSandbox, session: KitSandboxSession) -> None:
    sandbox.clock += timedelta(seconds=301)
    await sandbox.reap()


@pytest.mark.parametrize("act", [_destroy, _reap], ids=["destroy", "reap"])
async def test_an_end_whose_exec_kill_raises_is_aborted_and_leaves_the_session_live(
    act: Callable[[FakeSandbox, KitSandboxSession], Awaitable[None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await _with_unkillable_exec(sandbox, monkeypatch, "unkillable")

    with pytest.raises(SandboxActsFailedError) as raised:
        await act(sandbox, session)
    assert raised.value.subgroup(lambda error: "killing the execs" in str(error)) is not None

    row, hold = await sandbox.session_ledger.read_key("unkillable")
    assert row is not None
    assert (row.state, hold) == ("running", None)
    assert sandbox.objects_of("unkillable")
    assert await sandbox.get_session(session.id) is session


async def test_a_sleep_whose_exec_kill_raises_after_its_compute_stopped_leaves_the_row_asleep_then_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await _with_unkillable_exec(sandbox, monkeypatch, "unkillable")

    with pytest.raises(SandboxActsFailedError, match="killing the execs"):
        await sandbox.sleep_session(session.id)

    row, hold = await sandbox.session_ledger.read_key("unkillable")
    assert row is not None
    assert (row.state, row.state_cause, hold) == ("asleep", "sleep", None)
    assert sandbox.held_sessions._held.get(session.id) is None
    assert await sandbox.recover_orphans() == []
    woken = await sandbox.create_session(session_spec(workspace_key="unkillable", durability="persistent"))
    assert woken.id == row.id


async def test_a_sleep_whose_exec_kill_raises_and_whose_release_is_lost_raises_the_loss_noting_the_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await _with_unkillable_exec(sandbox, monkeypatch, "unkillable-lost")

    async def _lost(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(sandbox.session_ledger, "release", _lost)
    with pytest.raises(ClaimLostError) as raised:
        await sandbox.sleep_session(session.id)

    assert len(raised.value.__notes__) == 1
    assert raised.value.__notes__[0].startswith("the kill of the execs failed too: SandboxActsFailedError(")


async def test_a_peer_s_destroy_ends_the_creating_worker_s_held_session() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="peer-destroyed"))
    running = await session.exec_start(["cat"], timeout_seconds=60)
    await with_permissive_policy(sandbox.peer()).destroy_session(session.id)

    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.get_session(session.id)
    assert sandbox.held_sessions._held.get(session.id) is None
    assert [item async for item in running.output][-1].exit_code == 0  # pyright: ignore[reportAttributeAccessIssue]


class _LackingRemoveDisksSandbox(FakeSandbox):
    """The fake without the remove-disks primitive: the base's refusing default stands."""

    _remove_workspace_disks = ManagedSandbox._remove_workspace_disks


async def test_a_peer_s_destroy_that_needs_the_lacking_remove_disks_primitive_is_refused_before_it_ends_anything() -> (
    None
):
    sandbox = with_permissive_policy(_LackingRemoveDisksSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="peer-lacking", durability="persistent"))
    await session.put_file("kept.txt", b"kept")
    objects_before = dict(sandbox.objects)
    peer = with_permissive_policy(sandbox.peer())

    with pytest.raises(SandboxVerbNotSupportedError) as refused:
        await peer.destroy_session(session.id)

    assert str(refused.value) == "remove_workspace: not supported by _LackingRemoveDisksSandbox"
    row, _ = await sandbox.session_ledger.read_key("peer-lacking")
    assert row is not None
    assert row.state == "running"
    assert sandbox.objects == objects_before
    assert sandbox.destroyed == []

    await peer.destroy_session(session.id, remove_workspace=False)

    assert await sandbox.session_ledger.read_key("peer-lacking") == (None, None)
    assert sandbox.objects_of("peer-lacking") == []
    assert b"kept" in sandbox._persistent["peer-lacking"].values()


async def test_a_peer_s_destroy_of_an_ephemeral_session_on_a_provider_lacking_the_remove_disks_primitive_ends_it() -> (
    None
):
    sandbox = with_permissive_policy(_LackingRemoveDisksSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="peer-lacking-eph"))

    await with_permissive_policy(sandbox.peer()).destroy_session(session.id)

    assert await sandbox.session_ledger.read_key("peer-lacking-eph") == (None, None)
    assert sandbox.objects_of("peer-lacking-eph") == []


async def test_a_peer_s_sleep_leaves_the_creating_worker_a_reader_s_handle_on_the_asleep_row() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="peer-slept", durability="persistent"))
    await with_permissive_policy(sandbox.peer()).sleep_session(session.id)

    handle = await sandbox.get_session(session.id)

    assert handle is not session
    assert (await handle.info()).state == "asleep"
    with pytest.raises(SandboxSessionNotHeldError):
        await handle.exec(["true"], timeout_seconds=5)
    assert sandbox.held_sessions._held.get(session.id) is None


async def _brought_up_again_by_a_peer(sandbox: FakeSandbox, session: KitSandboxSession) -> None:
    peer = with_permissive_policy(sandbox.peer())
    await peer.sleep_session(session.id)
    woken = await peer.create_session(session_spec(workspace_key=session.workspace_key, durability="persistent"))
    assert woken.id == session.id


async def test_a_peer_s_sleep_and_wake_at_one_clock_instant_ends_the_creating_worker_s_held_session() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="rewoken", durability="persistent"))
    await _brought_up_again_by_a_peer(sandbox, session)

    handle = await sandbox.get_session(session.id)

    assert handle is not session
    assert sandbox.held_sessions._held.get(session.id) is None
    with pytest.raises(SandboxSessionNotHeldError):
        await handle.exec(["true"], timeout_seconds=5)


async def _stale_after_a_peer_s_wake(workspace_key: str) -> tuple[FakeSandbox, KitSandboxSession, str]:
    """A worker's held session a peer slept and woke, and the descriptor of the woken object."""
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key=workspace_key, durability="persistent"))
    await session.put_file("kept.txt", b"kept")
    await _brought_up_again_by_a_peer(sandbox, session)
    [woken_object] = sandbox.objects_of(workspace_key)
    woken = woken_object.descriptor
    assert woken != _runtime_id(sandbox, session.id)
    return sandbox, session, woken


async def test_a_destroy_through_a_handle_a_peer_slept_and_woke_ends_the_woken_compute_with_the_row() -> None:
    sandbox, session, woken = await _stale_after_a_peer_s_wake("stale-destroy")

    await sandbox.destroy_session(session.id)

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert not sandbox.objects_of("stale-destroy")
    assert (woken, False) in sandbox.destroyed
    assert "stale-destroy" not in sandbox._persistent
    assert sandbox.held_sessions._held == {}


async def test_a_sleep_through_a_handle_a_peer_slept_and_woke_stops_the_woken_compute() -> None:
    sandbox, session, woken = await _stale_after_a_peer_s_wake("stale-sleep")

    await sandbox.sleep_session(session.id)

    row = await sandbox.session_ledger.read_row(session.id)
    assert row is not None
    assert (row.state, row.state_cause) == ("asleep", "sleep")
    assert not sandbox.objects_of("stale-sleep")
    assert b"kept" in sandbox._persistent["stale-sleep"].values()
    assert sandbox.held_sessions._held == {}
    assert await sandbox.recover_orphans() == []
    assert woken not in {obj.descriptor for obj in await sandbox._list_labelled_objects()}


async def test_a_reap_through_a_handle_a_peer_slept_and_woke_ends_the_woken_compute_with_the_row() -> None:
    sandbox, session, woken = await _stale_after_a_peer_s_wake("stale-reap")
    sandbox.clock += timedelta(seconds=600)

    assert await sandbox.reap() == [session.id]

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert not sandbox.objects_of("stale-reap")
    assert (woken, False) in sandbox.destroyed
    assert "stale-reap" in sandbox._persistent
    assert sandbox.held_sessions._held == {}


async def test_a_touch_on_a_held_session_a_peer_brought_up_again_is_refused_and_ends_it() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="stale-touch", durability="persistent"))
    await _brought_up_again_by_a_peer(sandbox, session)
    woken = await sandbox.session_ledger.read_row(session.id)
    assert woken is not None
    sandbox.clock += timedelta(seconds=60)

    with pytest.raises(SandboxSessionNotHeldError):
        await session.touch()

    assert sandbox.held_sessions._held.get(session.id) is None
    after = await sandbox.session_ledger.read_row(session.id)
    assert after is not None
    assert after.expires_at == woken.expires_at


async def test_a_destroy_cancelled_during_its_release_finishes_the_release() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="cut-release"))
    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, sandbox.session_ledger, "release")
        destroy = asyncio.create_task(sandbox.destroy_session(session.id))
        await wait_reached(releasing, "the destroy's release")
        destroy.cancel()
        with pytest.raises(asyncio.CancelledError):
            await destroy

    assert await sandbox.session_ledger.read_key("cut-release") == (None, None)
    assert not sandbox.objects_of("cut-release")


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_create_cancelled_during_its_running_write_ends_the_session_it_made_the_disks_kept(
    durability: str,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, sandbox.session_ledger, "release")
        create = asyncio.create_task(
            sandbox.create_session(session_spec(workspace_key="cut-create", durability=durability))
        )
        await wait_reached(releasing, "the create's release")
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create

    assert await sandbox.session_ledger.read_key("cut-create") == (None, None)
    assert not sandbox.objects_of("cut-create")
    assert ("cut-create" in sandbox._persistent) is (durability == "persistent")


def _is_running_write(kwargs: dict[str, object]) -> bool:
    fields = kwargs.get("fields")
    return kwargs.get("mode") == "write" and isinstance(fields, dict) and fields.get("state") == "running"


def _cancel_after_hops(task: asyncio.Task[Any], hops: int) -> None:
    """Cancel ``task`` once the event loop has run ``hops`` more steps."""
    loop = asyncio.get_running_loop()

    def _step(left: int) -> None:
        if left == 0:
            task.cancel()
        else:
            loop.call_soon(_step, left - 1)

    _step(hops)


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
@pytest.mark.parametrize("hops", range(8))
async def test_a_create_cancelled_at_each_step_after_its_running_write_ends_the_session_or_returns_it(
    durability: str, hops: int
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ledger = sandbox.session_ledger
    original = ledger.release
    create: asyncio.Task[KitSandboxSession] | None = None

    async def _release(*args: object, **kwargs: object) -> bool:
        written = await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if _is_running_write(kwargs):
            assert create is not None
            _cancel_after_hops(create, hops)
        return written

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "release", _release)
        create = asyncio.create_task(
            sandbox.create_session(session_spec(workspace_key="cut-after", durability=durability))
        )
        try:
            session = await create
        except asyncio.CancelledError:
            session = None

    if session is None:
        assert await ledger.read_key("cut-after") == (None, None)
        assert not sandbox.objects_of("cut-after")
        assert ("cut-after" in sandbox._persistent) is (durability == "persistent")
    else:
        assert sandbox.held_sessions._held.get(session.id) is session
        assert (await session.info()).state == "running"


class _UnlistingSandbox(FakeSandbox):
    """A provider whose listing names none of its objects: a session's compute is ended only through its runtime."""

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        return []


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_cancelled_create_ends_its_compute_through_the_runtime_it_made(durability: str) -> None:
    sandbox = with_permissive_policy(_UnlistingSandbox())
    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, sandbox.session_ledger, "release")
        create = asyncio.create_task(
            sandbox.create_session(session_spec(workspace_key="unlisted", durability=durability))
        )
        await wait_reached(releasing, "the create's release")
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create

    assert await sandbox.session_ledger.read_key("unlisted") == (None, None)
    assert not sandbox.objects_of("unlisted")


async def test_a_cancelled_create_s_end_leaves_a_peer_s_sleep_and_wake_in_its_gap_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    peer = with_permissive_policy(sandbox.peer())
    ledger = sandbox.session_ledger
    original_release = ledger.release
    original_read = ledger.read_row
    cancelled = False
    woken: list[KitSandboxSession] = []
    create: asyncio.Task[KitSandboxSession] | None = None

    async def _release(*args: object, **kwargs: object) -> bool:
        nonlocal cancelled
        written = await original_release(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if _is_running_write(kwargs):
            assert create is not None
            create.cancel()
            cancelled = True
        return written

    async def _read_row(row_id: str) -> object:
        if cancelled and not woken:
            await peer.sleep_session(row_id)
            woken.append(await peer.create_session(session_spec(workspace_key="peer-gap", durability="persistent")))
        return await original_read(row_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "release", _release)
        patch.setattr(ledger, "read_row", _read_row)
        create = asyncio.create_task(
            sandbox.create_session(session_spec(workspace_key="peer-gap", durability="persistent"))
        )
        with pytest.raises(asyncio.CancelledError):
            await create

    [session] = woken
    row, hold = await ledger.read_key("peer-gap")
    assert row is not None
    assert (row.id, row.state, hold) == (session.id, "running", None)
    assert sandbox.objects_of("peer-gap")
    assert peer.held_sessions._held.get(session.id) is session


async def test_a_peer_s_walk_while_a_cancelled_create_ends_its_session_makes_no_act() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    walked: list[list[str]] = []
    original_destroy = sandbox._destroy_session_resources

    async def _destroy(session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        await original_destroy(session, remove_workspace=remove_workspace)
        walked.append(await with_permissive_policy(sandbox.peer()).recover_orphans())

    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, sandbox.session_ledger, "release")
        patch.setattr(sandbox, "_destroy_session_resources", _destroy)
        create = asyncio.create_task(sandbox.create_session(session_spec(workspace_key="walk-gap")))
        await wait_reached(releasing, "the create's release")
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create

    assert walked == [[]]
    assert await sandbox.session_ledger.read_key("walk-gap") == (None, None)


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_create_whose_running_write_lost_its_claim_destroys_what_it_made_and_raises(durability: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ledger = sandbox.session_ledger
    original = ledger.release

    async def _release(workspace_key: str, *args: object, **kwargs: object) -> bool:
        if _is_running_write(kwargs):
            async with sandbox._store.client() as redis:
                await redis.delete(ledger._hold_key(workspace_key))
        return await original(workspace_key, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "release", _release)
        with pytest.raises(ClaimLostError, match=r"the hold of the create of .* was lost before its release"):
            await sandbox.create_session(session_spec(workspace_key="lost-write", durability=durability))

    assert not sandbox.objects_of("lost-write")
    assert ("lost-write" in sandbox._persistent) is (durability == "persistent")
    assert sandbox.held_sessions._held == {}


@in_virtual_time
async def test_a_cancelled_sleep_of_an_asleep_row_leaves_no_hold_and_the_next_act_does_not_wait() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="asleep-cut", durability="persistent"))
    await sandbox.sleep_session(session.id)
    ledger = sandbox.session_ledger
    with pytest.MonkeyPatch.context() as patch:
        aborting = slowed_call(patch, ledger, "abort")
        sleep = asyncio.create_task(sandbox.sleep_session(session.id))
        aborted = asyncio.create_task(aborting.wait())
        await asyncio.wait([sleep, aborted], return_when=asyncio.FIRST_COMPLETED)
        aborted.cancel()
        sleep.cancel()
        await asyncio.wait([sleep])

    assert await ledger.read_hold("asleep-cut") is None
    loop = asyncio.get_running_loop()
    started = loop.time()
    woken = await sandbox.create_session(session_spec(workspace_key="asleep-cut", durability="persistent"))
    assert loop.time() - started == 0
    assert woken.id == session.id


def _never_answering_release(sandbox: FakeSandbox, patch: pytest.MonkeyPatch) -> asyncio.Event:
    """Make every fenced release of ``sandbox``'s ledger wait for an answer that never comes."""
    releasing = asyncio.Event()

    async def _release(*_args: object, **_kwargs: object) -> bool:
        releasing.set()
        await asyncio.Event().wait()
        raise AssertionError("the release answered")

    patch.setattr(sandbox.session_ledger, "release", _release)
    return releasing


@in_virtual_time
async def test_a_destroy_whose_release_never_answers_ends_once_its_claim_s_timeout_passed() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="silent-ledger"))
    loop = asyncio.get_running_loop()
    with overridden_settings(sandbox, create_timeout_seconds=0.2), pytest.MonkeyPatch.context() as patch:
        _never_answering_release(sandbox, patch)
        started = loop.time()
        with pytest.raises(
            ClaimExitUnansweredError, match="did not end within its claim's timeout; what it wrote is not known"
        ):
            await asyncio.wait_for(sandbox.destroy_session(session.id), WAIT_TIMEOUT_S)
    assert loop.time() - started == pytest.approx(0.2)


@in_virtual_time
async def test_a_cancelled_destroy_whose_release_never_answers_raises_the_cancel_with_the_lost_hold_noted() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="silent-cut"))
    loop = asyncio.get_running_loop()
    with overridden_settings(sandbox, create_timeout_seconds=0.2), pytest.MonkeyPatch.context() as patch:
        releasing = _never_answering_release(sandbox, patch)
        started = loop.time()
        destroy = asyncio.create_task(sandbox.destroy_session(session.id))
        await releasing.wait()
        destroy.cancel()
        done, _ = await asyncio.wait([destroy], timeout=WAIT_TIMEOUT_S)
    assert done
    assert loop.time() - started == pytest.approx(0.2)
    with pytest.raises(asyncio.CancelledError) as raised:
        destroy.result()
    [note] = raised.value.__notes__
    assert "ClaimExitUnansweredError" in note
    assert "did not end within its claim's timeout; what it wrote is not known" in note


@in_virtual_time
async def test_a_destroy_cancelled_while_a_one_shot_is_slow_to_die_is_aborted_and_leaves_the_session_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="slow-kill", durability="persistent"))
    started = asyncio.Event()

    dying = asyncio.Event()

    async def slow_to_die(*_args: object, **_kwargs: object) -> ExecResult:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The destroy's kill cancelled the exec: the destroy is now inside the kill.
            dying.set()
            await asyncio.sleep(0.3)
            raise
        raise AssertionError("the exec was never ended")

    monkeypatch.setattr(held_runtime(session), "exec", slow_to_die)
    caller = asyncio.create_task(session.exec(["true"], timeout_seconds=60))
    await started.wait()
    destroy = asyncio.create_task(sandbox.destroy_session(session.id))
    await dying.wait()
    destroy.cancel()

    with pytest.raises(asyncio.CancelledError):
        await destroy
    with pytest.raises(SandboxError, match="ended while its exec ran"):
        await caller
    await asyncio.sleep(0.05)
    row, hold = await sandbox.session_ledger.read_key("slow-kill")
    assert row is not None
    assert (row.state, hold) == ("running", None)
    assert sandbox.objects_of("slow-kill")
    assert sandbox.held_sessions._held.get(session.id) is session


async def test_a_reap_whose_end_fails_raises_a_failure_of_the_verb() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(session_spec(workspace_key="failing-reap", ttl_seconds=10))
    failure = SandboxError("destroy failed")
    sandbox.clock += timedelta(seconds=60)

    with (
        wrapped_primitive(sandbox, "_destroy_session_resources", raising(failure)),
        pytest.raises(SandboxError) as raised,
    ):
        await sandbox.reap()

    assert not isinstance(raised.value, SandboxRefusedError)
    assert error_kind(raised.value) is ErrorKind.UPSTREAM_ERROR
    assert raised.group_contains(SandboxError, match=r"^destroy failed", depth=1)


async def test_a_get_session_whose_end_of_its_stale_handle_fails_raises_a_failure_of_the_verb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await _with_unkillable_exec(sandbox, monkeypatch, "stale-kill")
    await with_permissive_policy(sandbox.peer()).destroy_session(session.id)

    with pytest.raises(SandboxError) as raised:
        await sandbox.get_session(session.id)

    assert not isinstance(raised.value, SandboxRefusedError)
    assert error_kind(raised.value) is ErrorKind.UPSTREAM_ERROR
    assert raised.group_contains(SandboxError, match=r"^kill refused")


def _running_write_unanswered(sandbox: FakeSandbox, patch: pytest.MonkeyPatch, *, lands: bool) -> None:
    """Make the create's running write wait for an answer that never comes; ``lands`` applies it first."""
    ledger = sandbox.session_ledger
    original = ledger.release

    async def _release(*args: object, **kwargs: object) -> bool:
        if not _is_running_write(kwargs):
            return await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if lands:
            await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        await asyncio.Event().wait()
        raise AssertionError("the running write answered")

    patch.setattr(ledger, "release", _release)


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
@in_virtual_time
async def test_a_create_whose_landed_running_write_never_answers_ends_the_session_it_made(durability: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    loop = asyncio.get_running_loop()
    with overridden_settings(sandbox, create_timeout_seconds=0.2), pytest.MonkeyPatch.context() as patch:
        _running_write_unanswered(sandbox, patch, lands=True)
        started = loop.time()
        with pytest.raises(ClaimExitUnansweredError, match="what it wrote is not known"):
            await asyncio.wait_for(
                sandbox.create_session(
                    session_spec(workspace_key="late-reply", durability=durability, ttl_seconds=None)
                ),
                WAIT_TIMEOUT_S,
            )
    assert loop.time() - started == pytest.approx(0.2)
    assert await sandbox.session_ledger.read_key("late-reply") == (None, None)
    assert not sandbox.objects_of("late-reply")
    assert ("late-reply" in sandbox._persistent) is (durability == "persistent")
    assert sandbox.held_sessions._held == {}


async def test_a_create_whose_unlanded_running_write_never_answers_destroys_its_runtime_for_the_walk() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with overridden_settings(sandbox, create_timeout_seconds=0.2), pytest.MonkeyPatch.context() as patch:
        _running_write_unanswered(sandbox, patch, lands=False)
        with pytest.raises(ClaimExitUnansweredError, match="what it wrote is not known"):
            await asyncio.wait_for(sandbox.create_session(session_spec(workspace_key="no-reply")), WAIT_TIMEOUT_S)
    row, _ = await sandbox.session_ledger.read_key("no-reply")
    assert row is not None
    assert row.state == "creating"
    assert not sandbox.objects_of("no-reply")
    assert sandbox.held_sessions._held == {}

    await asyncio.sleep(0.3)
    await sandbox.recover_orphans()
    assert await sandbox.session_ledger.read_key("no-reply") == (None, None)


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_create_whose_running_write_raised_after_its_send_ends_the_session_it_made(durability: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ledger = sandbox.session_ledger
    original = ledger.release

    async def _release(*args: object, **kwargs: object) -> bool:
        written = await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if _is_running_write(kwargs):
            raise ConnectionError("the reply was lost")
        return written

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "release", _release)
        with pytest.raises(ConnectionError, match="the reply was lost"):
            await sandbox.create_session(session_spec(workspace_key="lost-reply", durability=durability))

    assert await ledger.read_key("lost-reply") == (None, None)
    assert not sandbox.objects_of("lost-reply")
    assert ("lost-reply" in sandbox._persistent) is (durability == "persistent")
    assert sandbox.held_sessions._held == {}


@in_virtual_time
async def test_a_create_cancelled_during_its_release_on_a_ledger_then_silent_ends_within_its_bound() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ledger = sandbox.session_ledger
    original = ledger.release
    releasing = asyncio.Event()

    async def _silent_read(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    loop = asyncio.get_running_loop()
    with overridden_settings(sandbox, create_timeout_seconds=0.2), pytest.MonkeyPatch.context() as patch:

        async def _release(*args: object, **kwargs: object) -> bool:
            if not _is_running_write(kwargs):
                return await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
            releasing.set()
            await asyncio.sleep(0.02)
            written = await original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
            patch.setattr(ledger, "read_row", _silent_read)
            return written

        patch.setattr(ledger, "release", _release)
        create = asyncio.create_task(sandbox.create_session(session_spec(workspace_key="silent-end", ttl_seconds=None)))
        await releasing.wait()
        create.cancel()
        started = loop.time()
        done, _ = await asyncio.wait([create], timeout=WAIT_TIMEOUT_S)
    assert done
    assert loop.time() - started == pytest.approx(0.02 + 0.2)  # the release's own sleep, then the end's bound
    with pytest.raises(asyncio.CancelledError) as raised:
        create.result()
    [note] = raised.value.__notes__
    assert note.startswith("the end of the unreceived create of ")
    assert note.endswith(" was cut at 0.2 s")


async def test_a_sleep_of_a_gone_session_is_refused() -> None:
    with pytest.raises(SandboxSessionNotFoundError, match="sbx-gone"):
        await with_permissive_policy(FakeSandbox()).sleep_session("sbx-gone")


async def test_the_info_of_a_destroyed_session_is_refused() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec())
    await session.destroy()

    with pytest.raises(SandboxSessionNotFoundError, match=session.id):
        await sandbox.session_info(session.id, runtime=None)


class _ListedObjectKeepingSandbox(FakeSandbox):
    """A provider that lacks the destroy of a listed object."""

    _destroy_labelled_object = ManagedSandbox._destroy_labelled_object


async def test_a_walk_over_an_object_with_no_row_on_a_provider_lacking_its_destroy_is_refused() -> None:
    orphan = LabelledObject(workspace_key="ws-orphan", durability="ephemeral", descriptor="orphan-1")
    sandbox = with_permissive_policy(_ListedObjectKeepingSandbox(orphans=[orphan]))

    with pytest.raises(SandboxActsFailedError) as failed:
        await sandbox.recover_orphans()
    assert any(
        isinstance(error, SandboxVerbNotSupportedError)
        and str(error) == "the destroy of a listed object: not supported by _ListedObjectKeepingSandbox"
        for error in failed.value.exceptions
    )
    assert sandbox.orphans == [orphan]


def _running_write_landing_then_raising(original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
    async def _release(*args: object, **kwargs: object) -> bool:
        written = await original(*args, **kwargs)
        if _is_running_write(kwargs):
            raise SandboxError("the store's reply was lost")
        return written

    return _release


def _running_write_raising_before_landing(original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
    async def _release(*args: object, **kwargs: object) -> bool:
        if _is_running_write(kwargs):
            raise SandboxError("the store refused the write")
        return await original(*args, **kwargs)

    return _release


def _running_write_landing_then_unanswered(original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
    async def _release(*args: object, **kwargs: object) -> bool:
        written = await original(*args, **kwargs)
        if _is_running_write(kwargs):
            await asyncio.Event().wait()
        return written

    return _release


async def _fail_create(
    sandbox: FakeSandbox, spec: SandboxSessionSpec, release: Callable[[Callable[..., Awaitable[bool]]], Any]
) -> None:
    ledger = sandbox.session_ledger
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "release", release(ledger.release))
        with pytest.raises((SandboxError, ClaimExitUnansweredError)):
            await sandbox.create_session(spec)


@pytest.mark.parametrize(
    "release",
    [
        _running_write_landing_then_raising,
        _running_write_raising_before_landing,
        _running_write_landing_then_unanswered,
    ],
    ids=["landed-then-raised", "raised-before-landing", "landed-then-unanswered"],
)
@in_virtual_time
async def test_a_failed_wake_ends_its_compute_and_leaves_the_row_asleep_as_it_found_it(
    release: Callable[[Callable[..., Awaitable[bool]]], Any],
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with overridden_settings(sandbox, create_timeout_seconds=0.3):
        session = await sandbox.create_session(session_spec(workspace_key="failed-wake", durability="persistent"))
        await sandbox.sleep_session(session.id)

        await _fail_create(sandbox, session_spec(workspace_key="failed-wake", durability="persistent"), release)

    row, hold = await sandbox.session_ledger.read_key("failed-wake")
    assert row is not None
    assert (row.id, row.state, row.state_cause, row.holder, hold) == (session.id, "asleep", "sleep", "", None)
    assert not sandbox.objects_of("failed-wake")
    assert sandbox.held_sessions._held.get(session.id) is None


async def test_a_failed_wake_whose_provider_create_raises_leaves_the_row_asleep_as_it_found_it() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="refused-wake", durability="persistent"))
    await sandbox.sleep_session(session.id)

    with (
        wrapped_primitive(sandbox, "_create_session_resources", raising(SandboxError("engine refused"))),
        pytest.raises(SandboxError, match="engine refused"),
    ):
        await sandbox.create_session(session_spec(workspace_key="refused-wake", durability="persistent"))

    row, hold = await sandbox.session_ledger.read_key("refused-wake")
    assert row is not None
    assert (row.id, row.state, row.state_cause, row.holder, hold) == (session.id, "asleep", "sleep", "", None)


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
async def test_a_create_whose_running_write_raises_before_landing_frees_the_key_and_ends_its_compute(
    durability: str,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())

    await _fail_create(
        sandbox, session_spec(workspace_key="unwritten", durability=durability), _running_write_raising_before_landing
    )

    assert await sandbox.session_ledger.read_key("unwritten") == (None, None)
    assert not sandbox.objects_of("unwritten")
