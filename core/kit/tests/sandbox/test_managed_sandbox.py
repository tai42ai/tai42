"""``ManagedSandbox`` over its ledger and a provider's primitives: its reads, its clock, and the ends of its sessions.

Which disks the reap, the destroy and the sleep each keep, what a repeated end does, and the
compute each ends where a peer slept and woke the session since the handle was made.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.sandbox import (
    SandboxActsFailedError,
    SandboxError,
    SandboxRefusedError,
    SandboxSessionNotFoundError,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import KitSandboxSession, ListedCompute, ManagedSandbox, ProviderRef
from tai42_kit.sandbox.conformance_harness import raising, with_permissive_policy, wrapped_primitive
from tai42_kit.sandbox.markers import MARKER_SANDBOX

from .fakes import FakeSandbox, session_spec


def _computes_of(sandbox: FakeSandbox, workspace_key: str) -> list[object]:
    return [obj.provider_ref["id"] for obj in sandbox.objects_of(workspace_key)]


def _acts(sandbox: FakeSandbox, name: str) -> list[object]:
    return [subject for act, subject in sandbox.acts if act == name]


# -- the reads ----------------------------------------------------------------------------------


async def test_a_consumer_label_in_the_reserved_namespace_is_rejected_loudly() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSpecRejectedError, match="which is kit-owned"):
        await sandbox.create_session(session_spec(workspace_key="alpha", labels={MARKER_SANDBOX: "spoof"}))
    assert sandbox.created_specs == []


async def test_get_session_raises_not_found_when_absent() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.get_session("nope")


async def test_the_info_of_an_absent_session_is_refused() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSessionNotFoundError, match="nope"):
        await sandbox.session_info("nope")


async def test_list_sessions_reports_every_live_session() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.create_session(session_spec(workspace_key="a"))
    second = await sandbox.create_session(session_spec(workspace_key="b"))

    ids = {info.id for info in await sandbox.list_sessions()}
    assert ids == {first.id, second.id}


async def test_the_default_clock_tracks_wall_time() -> None:
    class _WallClockSandbox(FakeSandbox):
        def _now(self) -> datetime:
            return ManagedSandbox._now(self)

    sandbox = with_permissive_policy(_WallClockSandbox())
    before = datetime.now(UTC)
    session = await sandbox.create_session(session_spec(ttl_seconds=300))
    info = await session.info()
    after = datetime.now(UTC)
    assert before <= info.created_at <= after
    assert info.expires_at is not None
    assert before <= info.expires_at - timedelta(seconds=300) <= after


# -- the reap -----------------------------------------------------------------------------------


async def test_reap_ends_only_the_expired_keeps_their_disks_and_returns_their_ids() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    live = await sandbox.create_session(session_spec(workspace_key="live", ttl_seconds=1000))
    stale = await sandbox.create_session(session_spec(workspace_key="stale", ttl_seconds=10))
    stale_computes = _computes_of(sandbox, "stale")

    sandbox.clock += timedelta(seconds=100)
    reaped = await sandbox.reap()

    assert reaped == [stale.id]
    assert _acts(sandbox, "destroy compute") == stale_computes
    assert _acts(sandbox, "remove disks") == []
    assert (await sandbox.get_session(live.id)).id == live.id
    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.get_session(stale.id)


async def test_a_reap_whose_first_end_raises_ends_every_other_expired_session_then_raises() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    for key in ("a", "b", "c"):
        await sandbox.create_session(session_spec(workspace_key=key, ttl_seconds=10))
    failing, *others = await sandbox.session_ledger.list_rows()
    failure = SandboxError("destroy failed")

    def destroy(original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
        async def _destroy(provider_ref: ProviderRef) -> bool:
            if provider_ref == failing.provider_ref:
                raise failure
            return await original(provider_ref)

        return _destroy

    sandbox.clock += timedelta(seconds=60)
    with wrapped_primitive(sandbox, "_destroy_compute", destroy), pytest.raises(SandboxActsFailedError) as raised:
        await sandbox.reap()

    assert raised.value.exceptions == (failure,)
    assert failure.__notes__ == [f"the act that failed: the reap of {failing.id} on workspace {failing.workspace_key}"]
    assert raised.value.__notes__ == [f"made: {row.id}" for row in others]
    assert [row.id for row in await sandbox.session_ledger.list_rows()] == [failing.id]
    assert [obj.workspace_key for obj in sandbox.objects.values()] == [failing.workspace_key]


async def test_a_reap_whose_end_fails_raises_a_failure_of_the_verb() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(session_spec(workspace_key="failing-reap", ttl_seconds=10))
    sandbox.clock += timedelta(seconds=60)

    with (
        wrapped_primitive(sandbox, "_destroy_compute", raising(SandboxError("destroy failed"))),
        pytest.raises(SandboxError) as raised,
    ):
        await sandbox.reap()

    assert not isinstance(raised.value, SandboxRefusedError)
    assert error_kind(raised.value) is ErrorKind.UPSTREAM_ERROR
    assert raised.group_contains(SandboxError, match=r"^destroy failed", depth=1)


async def test_reap_preserves_a_persistent_workspace() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.create_session(session_spec(workspace_key="keep", durability="persistent", ttl_seconds=1))
    await first.put_file("data.txt", b"kept")

    sandbox.clock += timedelta(seconds=10)
    await sandbox.reap()

    second = await sandbox.create_session(session_spec(workspace_key="keep", durability="persistent"))
    assert await second.get_file("data.txt") == b"kept"


# -- the destroy and the sleep ------------------------------------------------------------------


async def test_destroy_session_removes_the_workspace_and_is_idempotent() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="gone", durability="persistent"))
    await session.put_file("data.txt", b"bytes")
    computes = _computes_of(sandbox, "gone")

    for _ in range(2):
        await sandbox.destroy_session(session.id)
        assert _acts(sandbox, "destroy compute") == computes
        assert _acts(sandbox, "remove disks") == ["gone"]
        assert await sandbox.session_ledger.read_workspace_row("gone") is None

    replacement = await sandbox.create_session(session_spec(workspace_key="gone", durability="persistent"))
    with pytest.raises(SandboxError):
        await replacement.get_file("data.txt")


async def test_a_sleep_of_a_gone_session_is_refused() -> None:
    with pytest.raises(SandboxSessionNotFoundError, match="sbx-gone"):
        await with_permissive_policy(FakeSandbox()).sleep_session("sbx-gone")


class _LackingRemoveDisksSandbox(FakeSandbox):
    """The fake without the remove-disks primitive: the base's refusing default stands."""

    _remove_disks = ManagedSandbox._remove_disks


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
    assert (await session.info()).state == "running"
    assert sandbox.objects == objects_before

    await peer.destroy_session(session.id, remove_workspace=False)

    assert await sandbox.session_ledger.read_workspace_row("peer-lacking") is None
    assert sandbox.objects_of("peer-lacking") == []
    assert b"kept" in sandbox.disks_of("peer-lacking")[0].values()


async def test_a_peer_s_destroy_of_an_ephemeral_session_on_a_provider_lacking_the_remove_disks_primitive_ends_it() -> (
    None
):
    sandbox = with_permissive_policy(_LackingRemoveDisksSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="peer-lacking-eph"))

    await with_permissive_policy(sandbox.peer()).destroy_session(session.id)

    assert await sandbox.session_ledger.read_workspace_row("peer-lacking-eph") is None
    assert sandbox.objects_of("peer-lacking-eph") == []


async def _woken_by_a_peer(workspace_key: str) -> tuple[FakeSandbox, KitSandboxSession, list[object]]:
    """A worker's session a peer slept and woke since, and the ids of its computes now."""
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key=workspace_key, durability="persistent"))
    await session.put_file("kept.txt", b"kept")
    first = _computes_of(sandbox, workspace_key)
    peer = with_permissive_policy(sandbox.peer())
    await peer.sleep_session(session.id)
    woken = await peer.create_session(session_spec(workspace_key=workspace_key, durability="persistent"))
    assert woken.id == session.id
    computes = _computes_of(sandbox, workspace_key)
    assert computes != first
    return sandbox, session, computes


async def test_a_destroy_of_a_session_a_peer_slept_and_woke_ends_the_woken_compute_with_the_row() -> None:
    sandbox, session, woken = await _woken_by_a_peer("woken-destroy")

    await session.destroy()

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert _acts(sandbox, "destroy compute") == woken
    assert "woken-destroy" not in sandbox._persistent


async def test_a_sleep_of_a_session_a_peer_slept_and_woke_stops_the_woken_compute() -> None:
    sandbox, session, woken = await _woken_by_a_peer("woken-sleep")

    await sandbox.sleep_session(session.id)

    info = await session.info()
    assert (info.state, info.state_cause) == ("asleep", "sleep")
    assert _acts(sandbox, "destroy compute") == woken
    assert b"kept" in sandbox.disks_of("woken-sleep")[0].values()


async def test_a_reap_of_a_session_a_peer_slept_and_woke_ends_the_woken_compute_with_the_row() -> None:
    sandbox, session, woken = await _woken_by_a_peer("woken-reap")
    sandbox.clock += timedelta(seconds=600)

    assert await sandbox.reap() == [session.id]

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert _acts(sandbox, "destroy compute") == woken
    assert "woken-reap" in sandbox._persistent


# -- the recovery's return ----------------------------------------------------------------------


async def test_recover_orphans_ends_each_compute_with_no_row_and_returns_an_act_for_each() -> None:
    sandbox = FakeSandbox(
        orphans=[
            ListedCompute(
                workspace_key=key, durability="persistent", row_id=None, provider_ref={"id": f"compute-of-{key}"}
            )
            for key in ("orphan-a", "orphan-b")
        ]
    )
    assert len(await sandbox.recover_orphans()) == 2
    assert sandbox.orphans == []


async def test_recover_orphans_returns_no_act_when_none_remain() -> None:
    assert await FakeSandbox().recover_orphans() == []
