"""Each verb on a created session, in each state of its row and each durability, and against another worker's verb.

What a verb leaves is read at three places: the row, the key's computes, and the kept-disks entry
the next create of the key reads.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import pytest
from tai42_contract.sandbox import (
    SandboxActsFailedError,
    SandboxDurability,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxRefusedError,
    SandboxSessionBeingCreatedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox import KitSandboxSession, ListedCompute
from tai42_kit.sandbox.claims import Claim, ClaimLostError
from tai42_kit.sandbox.conformance_harness import (
    Primitive,
    delayed,
    followed_by,
    held,
    overridden_settings,
    preceded_by,
    raising,
    raising_on,
    raising_once_done,
    recovered_beside,
    unanswered,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.ledger import CreateOutcome, LapsedTakeOutcome, SessionRow
from tai42_kit.time_testing import in_virtual_time, park_until, wait_reached

from .fakes import FakeSandbox
from .ledger_cases import a_creating_row, stored_entries
from .replaced_method import replace_method
from .session_ways import KEPT_FILE, KEY, arrange, kept_disks_recorded, persistent_spec, row_of

# The silence bound of a claim a case leaves to lapse, and a wait past it.
_SHORT_SECONDS = 0.05
_PAST_SHORT_SECONDS = 0.15


async def _up(durability: SandboxDurability = "persistent", **spec: object) -> tuple[FakeSandbox, KitSandboxSession]:
    """A ``running`` session of :data:`KEY`, the acts of its create dropped."""
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(persistent_spec(durability=durability, **spec))
    await session.put_file(KEPT_FILE, b"kept")
    sandbox.acts.clear()
    return sandbox, session


async def _asleep() -> tuple[FakeSandbox, SessionRow]:
    sandbox = with_permissive_policy(FakeSandbox())
    row = await arrange(sandbox, CreateOutcome.WAKE)
    assert row is not None
    return sandbox, row


async def _creating(
    way: CreateOutcome, durability: SandboxDurability = "persistent", *, lapsed: bool = False
) -> tuple[FakeSandbox, SessionRow]:
    """A ``creating`` row of :data:`KEY` another worker's create holds, or ``lapsed``, its compute made and standing."""
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    ledger, claim = sandbox.session_ledger, Claim.new(_SHORT_SECONDS if lapsed else 60)
    new = a_creating_row(KEY, durability=durability)
    assert (await ledger.take_for_create(new, claim)).outcome is way
    row = await row_of(sandbox)
    assert row is not None
    if way is CreateOutcome.FIRST and durability == "persistent":
        await sandbox._ensure_disks(KEY, persistent_spec())
        assert await ledger.record_kept_disks(row, claim)
        row = await row_of(sandbox)
        assert row is not None
    if found is not None and way is CreateOutcome.WAKE:
        assert row.id == found.id
    sandbox.orphans.append(
        ListedCompute(workspace_key=KEY, durability=durability, row_id=row.id, provider_ref={"id": "half-made"})
    )
    if lapsed:
        await asyncio.sleep(_PAST_SHORT_SECONDS)
    sandbox.acts.clear()
    return sandbox, row


def _acts(sandbox: FakeSandbox, name: str) -> list[object]:
    return [subject for act, subject in sandbox.acts if act == name]


def _peer(sandbox: FakeSandbox) -> FakeSandbox:
    """Another worker, whose clock is past this one's."""
    peer = with_permissive_policy(sandbox.peer())
    peer.clock = sandbox.clock + timedelta(seconds=1)
    return peer


# -- touch --------------------------------------------------------------------------------------


@pytest.mark.parametrize("durability", ["persistent", "ephemeral"])
async def test_a_touch_moves_a_running_session_s_expiry(durability: SandboxDurability) -> None:
    sandbox, session = await _up(durability)
    sandbox.clock += timedelta(seconds=120)

    await session.touch()

    info = await session.info()
    assert (info.state, info.expires_at) == ("running", sandbox.clock + timedelta(seconds=300))
    assert info.ttl_seconds == 300


async def test_a_touch_of_an_asleep_session_moves_its_expiry_and_leaves_it_asleep() -> None:
    sandbox, row = await _asleep()
    sandbox.clock += timedelta(seconds=120)

    await sandbox.touch_session(row.id)

    info = await sandbox.session_info(row.id)
    assert (info.state, info.expires_at) == ("asleep", sandbox.clock + timedelta(seconds=300))


async def test_a_touch_of_a_session_being_created_leaves_its_create_its_row() -> None:
    sandbox, row = await _creating(CreateOutcome.WAKE)

    await sandbox.touch_session(row.id)

    after = await row_of(sandbox)
    assert after is not None
    assert (after.state, after.claim) == ("creating", row.claim)


async def test_a_touch_of_a_session_with_no_ttl_is_refused() -> None:
    _, session = await _up(ttl_seconds=None)

    with pytest.raises(SandboxSessionHasNoTtlError, match=r"^this session has no TTL$"):
        await session.touch()

    assert (await session.info()).expires_at is None


async def test_a_touch_of_a_gone_session_is_refused() -> None:
    sandbox, session = await _up()
    await session.destroy()

    with pytest.raises(SandboxSessionNotFoundError):
        await session.touch()

    assert await sandbox.session_ledger.read_row(session.id) is None


async def test_a_touch_whose_session_goes_before_its_write_never_writes_the_row_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session = await _up()
    destroy = preceded_by(lambda: _peer(sandbox).destroy_session(session.id))
    replace_method(monkeypatch, sandbox.session_ledger, "touch", destroy)

    with pytest.raises(SandboxSessionNotFoundError):
        await session.touch()

    assert await sandbox.session_ledger.list_rows() == []
    assert await sandbox.session_ledger.read_row(session.id) is None


@pytest.mark.parametrize("ttl_seconds", [3600, None])
async def test_a_touch_goes_by_the_ttl_of_the_session_woken_before_its_write(
    ttl_seconds: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, session = await _up(ttl_seconds=60)
    peer = _peer(sandbox)

    async def _sleep_and_wake() -> None:
        await peer.sleep_session(session.id)
        await peer.create_session(persistent_spec(ttl_seconds=ttl_seconds))

    ledger = sandbox.session_ledger
    replace_method(monkeypatch, ledger, "touch", preceded_by(_sleep_and_wake))
    # Past the wake's clock, so the touch moves the end the wake wrote.
    sandbox.clock += timedelta(seconds=5)

    if ttl_seconds is None:
        with pytest.raises(SandboxSessionHasNoTtlError):
            await session.touch()
        assert (await session.info()).expires_at is None
    else:
        await session.touch()
        assert (await session.info()).expires_at == sandbox.clock + timedelta(seconds=ttl_seconds)


# -- sleep --------------------------------------------------------------------------------------


async def test_a_sleep_ends_the_compute_keeps_the_disks_and_the_provider_s_ref() -> None:
    sandbox, session = await _up()
    running = await row_of(sandbox)
    assert running is not None
    assert running.provider_ref is not None

    await sandbox.sleep_session(session.id)

    row = await row_of(sandbox)
    assert row is not None
    assert (row.state, row.state_cause, row.state_detail) == ("asleep", "sleep", None)
    assert row.provider_ref == running.provider_ref
    assert sandbox.acts == [("destroy compute", running.provider_ref["id"])]
    assert sandbox.objects_of(KEY) == []
    assert b"kept" in sandbox.disks_of(KEY)[0].values()
    assert not await kept_disks_recorded(sandbox)


async def test_a_sleep_of_an_asleep_session_changes_nothing() -> None:
    sandbox, row = await _asleep()

    await sandbox.sleep_session(row.id)

    assert await row_of(sandbox) == row
    assert sandbox.acts == []


async def test_a_sleep_of_an_ephemeral_session_is_refused_and_leaves_it_running() -> None:
    sandbox, session = await _up("ephemeral")

    with pytest.raises(
        SandboxEphemeralSleepError, match=r"^an ephemeral session cannot sleep: its one disk dies with its compute$"
    ):
        await sandbox.sleep_session(session.id)

    assert (await session.info()).state == "running"
    assert sandbox.acts == []


@pytest.mark.parametrize("lapsed", [False, True])
async def test_a_sleep_of_a_session_being_created_is_refused(lapsed: bool) -> None:
    sandbox, row = await _creating(CreateOutcome.WAKE, lapsed=lapsed)

    with pytest.raises(
        SandboxSessionBeingCreatedError, match=rf"^a session is being created on workspace {re.escape(KEY)}$"
    ):
        await sandbox.sleep_session(row.id)

    assert await row_of(sandbox) == row
    assert sandbox.acts == []


async def test_a_sleep_whose_compute_does_not_end_can_be_run_again() -> None:
    sandbox, session = await _up()

    with wrapped_primitive(sandbox, "_destroy_compute", raising(OSError("no answer"))), pytest.raises(SandboxError):
        await sandbox.sleep_session(session.id)
    assert (await session.info()).state == "running"

    await sandbox.sleep_session(session.id)
    assert (await session.info()).state == "asleep"


# -- a sleep against another worker's verb -------------------------------------------------------


@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_sleep_whose_session_is_destroyed_meanwhile_finds_it_gone_and_writes_no_row_back(
    remove_workspace: bool,
) -> None:
    sandbox, session = await _up()
    destroy = preceded_by(lambda: _peer(sandbox).destroy_session(session.id, remove_workspace=remove_workspace))

    with wrapped_primitive(sandbox, "_destroy_compute", destroy), pytest.raises(SandboxSessionNotFoundError):
        await sandbox.sleep_session(session.id)

    assert await sandbox.session_ledger.list_rows() == []
    assert await sandbox.session_ledger.read_row(session.id) is None
    assert await kept_disks_recorded(sandbox) is not remove_workspace


async def test_a_sleep_whose_session_is_slept_meanwhile_is_done() -> None:
    sandbox, session = await _up()

    with wrapped_primitive(sandbox, "_destroy_compute", preceded_by(lambda: _peer(sandbox).sleep_session(session.id))):
        await sandbox.sleep_session(session.id)

    assert (await session.info()).state == "asleep"
    assert sandbox.objects_of(KEY) == []


async def test_a_sleep_whose_session_is_slept_and_woken_meanwhile_ends_the_woken_compute_too() -> None:
    sandbox, session = await _up()
    peer = _peer(sandbox)

    async def _sleep_and_wake() -> None:
        await peer.sleep_session(session.id)
        await peer.create_session(persistent_spec())

    with wrapped_primitive(sandbox, "_destroy_compute", preceded_by(_sleep_and_wake)):
        await sandbox.sleep_session(session.id)

    assert (await session.info()).state == "asleep"
    assert sandbox.objects_of(KEY) == []


async def test_a_sleep_that_meets_a_wake_under_way_is_refused_and_leaves_the_wake_its_row() -> None:
    sandbox, session = await _up()
    peer = _peer(sandbox)

    async def _sleep_and_take() -> None:
        await peer.sleep_session(session.id)
        taken = await peer.session_ledger.take_for_create(a_creating_row(KEY), Claim.new(60))
        assert taken.outcome is CreateOutcome.WAKE

    with (
        wrapped_primitive(sandbox, "_destroy_compute", preceded_by(_sleep_and_take)),
        pytest.raises(SandboxSessionBeingCreatedError),
    ):
        await sandbox.sleep_session(session.id)

    assert (await sandbox.session_info(session.id)).state == "creating"


# -- destroy ------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["running", "asleep"])
@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_destroy_of_a_persistent_session_removes_its_row_and_keeps_its_disks_unless_asked(
    state: str, remove_workspace: bool
) -> None:
    sandbox, session = await _up()
    if state == "asleep":
        await sandbox.sleep_session(session.id)

    await sandbox.destroy_session(session.id, remove_workspace=remove_workspace)

    assert await sandbox.session_ledger.list_rows() == []
    assert await row_of(sandbox) is None
    assert sandbox.objects_of(KEY) == []
    assert _acts(sandbox, "remove disk") == ([(KEY, "workspace"), (KEY, "home")] if remove_workspace else [])
    assert await kept_disks_recorded(sandbox) is not remove_workspace

    again = await sandbox.create_session(persistent_spec())
    if remove_workspace:
        with pytest.raises(SandboxError):
            await again.get_file(KEPT_FILE)
    else:
        assert await again.get_file(KEPT_FILE) == b"kept"


@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_destroy_of_an_ephemeral_session_ends_it_and_records_no_disks(remove_workspace: bool) -> None:
    sandbox, session = await _up("ephemeral")

    await sandbox.destroy_session(session.id, remove_workspace=remove_workspace)

    assert await row_of(sandbox) is None
    assert sandbox.objects_of(KEY) == []
    assert _acts(sandbox, "remove disk") == []
    assert not await kept_disks_recorded(sandbox)


async def test_a_destroy_of_a_gone_session_does_nothing() -> None:
    sandbox = with_permissive_policy(FakeSandbox())

    await sandbox.destroy_session("sbx-gone")

    assert sandbox.acts == []


@pytest.mark.parametrize("failing", ["_destroy_compute", "_remove_disk"])
async def test_a_destroy_that_fails_keeps_the_session_and_can_be_run_again(failing: str) -> None:
    sandbox, session = await _up()

    with wrapped_primitive(sandbox, failing, raising(OSError("no answer"))), pytest.raises(SandboxError) as raised:
        await sandbox.destroy_session(session.id)
    assert isinstance(raised.value.__cause__, OSError)
    assert (await session.info()).state == "running"

    await sandbox.destroy_session(session.id)
    assert await row_of(sandbox) is None
    assert KEY not in sandbox._persistent


# -- a destroy against another worker's verb ------------------------------------------------------


@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_destroy_whose_session_is_slept_meanwhile_removes_it(remove_workspace: bool) -> None:
    sandbox, session = await _up()

    with wrapped_primitive(sandbox, "_destroy_compute", preceded_by(lambda: _peer(sandbox).sleep_session(session.id))):
        await sandbox.destroy_session(session.id, remove_workspace=remove_workspace)

    assert await sandbox.session_ledger.list_rows() == []
    assert sandbox.objects_of(KEY) == []
    assert await kept_disks_recorded(sandbox) is not remove_workspace


async def test_a_destroy_whose_session_is_slept_and_woken_meanwhile_ends_the_woken_compute_too() -> None:
    sandbox, session = await _up()
    peer = _peer(sandbox)

    async def _sleep_and_wake() -> None:
        await peer.sleep_session(session.id)
        await peer.create_session(persistent_spec())

    with wrapped_primitive(sandbox, "_destroy_compute", preceded_by(_sleep_and_wake)):
        await sandbox.destroy_session(session.id)

    assert await sandbox.session_ledger.list_rows() == []
    assert sandbox.objects_of(KEY) == []
    assert KEY not in sandbox._persistent


@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_sleep_and_a_destroy_at_once_leave_no_row_and_no_compute(remove_workspace: bool) -> None:
    sandbox, session = await _up()
    peer = _peer(sandbox)

    slept, destroyed = await asyncio.gather(
        peer.sleep_session(session.id),
        sandbox.destroy_session(session.id, remove_workspace=remove_workspace),
        return_exceptions=True,
    )

    assert destroyed is None
    assert slept is None or isinstance(slept, SandboxSessionNotFoundError)
    assert await sandbox.session_ledger.list_rows() == []
    assert sandbox.objects_of(KEY) == []
    assert await kept_disks_recorded(sandbox) is not remove_workspace


@pytest.mark.parametrize("state", ["running", "asleep"])
async def test_a_destroy_overtaken_by_one_that_keeps_the_disks_leaves_no_removed_disks_recorded(state: str) -> None:
    sandbox, session = await _up()
    if state == "asleep":
        await sandbox.sleep_session(session.id)
    keep = followed_by(lambda: _peer(sandbox).destroy_session(session.id, remove_workspace=False))

    with wrapped_primitive(sandbox, "_remove_disk", keep):
        await sandbox.destroy_session(session.id)

    assert await row_of(sandbox) is None
    assert not await kept_disks_recorded(sandbox)
    assert (await (await sandbox.create_session(persistent_spec())).info()).state == "running"


async def test_a_destroy_whose_disks_went_under_a_wake_fails_and_can_be_run_again() -> None:
    sandbox, row = await _asleep()
    peer = _peer(sandbox)
    taken, go_on = asyncio.Event(), asyncio.Event()
    waking: list[asyncio.Task[KitSandboxSession]] = []

    async def _wake() -> None:
        waking.append(asyncio.create_task(peer.create_session(persistent_spec())))
        await wait_reached(taken, "the wake's take of the asleep row")

    with (
        wrapped_primitive(peer, "_create_compute", held(taken, go_on)),
        wrapped_primitive(sandbox, "_remove_disk", preceded_by(_wake)),
    ):
        with pytest.raises(SandboxError) as failed:
            await sandbox.destroy_session(row.id)
        go_on.set()
        with pytest.raises(SandboxError):
            await waking[0]

    assert not isinstance(failed.value, SandboxRefusedError)
    assert str(failed.value) == (
        f"the disks of workspace {KEY} were removed while its session {row.id} was being woken"
    )
    await sandbox.destroy_session(row.id)
    assert await row_of(sandbox) is None
    assert not await kept_disks_recorded(sandbox)
    assert (await (await sandbox.create_session(persistent_spec())).info()).state == "running"


# -- an end beside another worker's recovery --------------------------------------------------------


@pytest.mark.parametrize("verb", ["sleep", "reap"])
async def test_a_session_slept_beside_a_recovery_reads_slept_and_is_no_lost_compute(verb: str) -> None:
    sandbox, session = await _up(ttl_seconds=10)

    async def _end() -> None:
        if verb == "sleep":
            await sandbox.sleep_session(session.id)
        else:
            sandbox.clock += timedelta(seconds=10)
            assert await sandbox.reap() == [session.id]

    recovered = await recovered_beside(sandbox, _peer(sandbox), _end)

    info = await session.info()
    assert (info.state, info.state_cause, info.state_detail) == ("asleep", "sleep", None)
    assert recovered == []


async def test_a_session_whose_end_takes_a_while_is_no_lost_compute_to_a_recovery_after_it() -> None:
    sandbox, session = await _up()

    with wrapped_primitive(sandbox, "_destroy_compute", delayed(0.5)):
        recovered = await recovered_beside(sandbox, _peer(sandbox), lambda: sandbox.sleep_session(session.id))

    info = await session.info()
    assert (info.state, info.state_cause) == ("asleep", "sleep")
    assert recovered == []


@pytest.mark.parametrize(
    ("durability", "verb"), [("ephemeral", "reap"), ("ephemeral", "destroy"), ("persistent", "destroy")]
)
async def test_a_session_destroyed_beside_a_recovery_is_no_lost_compute(
    durability: SandboxDurability, verb: str
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)

    async def _end() -> None:
        if verb == "destroy":
            await sandbox.destroy_session(session.id)
        else:
            sandbox.clock += timedelta(seconds=10)
            assert await sandbox.reap() == [session.id]

    recovered = await recovered_beside(sandbox, _peer(sandbox), _end)

    assert await row_of(sandbox) is None
    assert recovered == []


# -- an end that fails, and the recovery after it ---------------------------------------------------


_FAILED_ONCE_ENDED = "the provider failed after the compute ended"


async def _end_failing(sandbox: FakeSandbox, session_id: str, verb: str) -> None:
    """Run ``verb`` on the session, expecting it to raise."""
    if verb == "reap":
        sandbox.clock += timedelta(seconds=10)
        with pytest.raises(SandboxActsFailedError):
            await sandbox.reap()
        return
    if verb == "sleep":
        end = sandbox.sleep_session(session_id)
    else:
        end = sandbox.destroy_session(session_id, remove_workspace=verb == "destroy-removing")
    with pytest.raises(SandboxError):
        await end


async def _assert_recovered_as_lost(sandbox: FakeSandbox, session_id: str, durability: SandboxDurability) -> None:
    """A peer's recovery finds the compute the failed end ended and acts on the row at once."""
    assert sandbox.objects_of(KEY) == []
    [act] = await _peer(sandbox).recover_orphans()
    assert act.startswith(f"the provider lists no compute for the running row {session_id} on workspace {KEY}")
    row = await row_of(sandbox)
    if durability == "persistent":
        assert row is not None
        assert (row.state, row.state_cause) == ("asleep", "recovered")
    else:
        assert row is None


@pytest.mark.parametrize(
    ("durability", "verb"),
    [
        ("persistent", "sleep"),
        ("persistent", "destroy"),
        ("persistent", "destroy-removing"),
        ("persistent", "reap"),
        ("ephemeral", "destroy"),
        ("ephemeral", "reap"),
    ],
)
async def test_an_end_whose_compute_end_raises_once_done_leaves_the_session_to_a_recovery_at_once(
    durability: SandboxDurability, verb: str
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)

    with wrapped_primitive(sandbox, "_destroy_compute", raising_once_done(SandboxError(_FAILED_ONCE_ENDED))):
        await _end_failing(sandbox, session.id, verb)

    await _assert_recovered_as_lost(sandbox, session.id, durability)


@pytest.mark.parametrize(
    ("durability", "verb", "failing"),
    [
        ("persistent", "destroy-removing", "_remove_disk"),
        ("persistent", "sleep", "write_asleep"),
        ("persistent", "reap", "write_asleep"),
        ("persistent", "destroy", "remove_ended"),
        ("ephemeral", "destroy", "remove_ended"),
        ("ephemeral", "reap", "remove_ended"),
    ],
)
async def test_an_end_whose_act_after_the_compute_end_raises_leaves_the_session_to_a_recovery_at_once(
    durability: SandboxDurability, verb: str, failing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)
    owner = sandbox if failing == "_remove_disk" else sandbox.session_ledger
    replace_method(monkeypatch, owner, failing, raising(OSError("no answer")))

    await _end_failing(sandbox, session.id, verb)
    monkeypatch.undo()

    await _assert_recovered_as_lost(sandbox, session.id, durability)


@pytest.mark.parametrize("verb", ["sleep", "destroy"])
async def test_an_end_cancelled_once_its_compute_ended_leaves_the_session_to_a_recovery_at_once(verb: str) -> None:
    sandbox, session = await _up()
    ended = asyncio.Event()

    with wrapped_primitive(sandbox, "_destroy_compute", unanswered(ended, done=True)):
        end = asyncio.create_task(
            sandbox.sleep_session(session.id) if verb == "sleep" else sandbox.destroy_session(session.id)
        )
        await wait_reached(ended, "the end's stop of the compute")
        end.cancel()
        with pytest.raises(asyncio.CancelledError):
            await end

    await _assert_recovered_as_lost(sandbox, session.id, "persistent")


async def test_an_end_whose_entry_cannot_be_ended_raises_its_own_failure_noting_the_entry_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session = await _up()
    ledger = sandbox.session_ledger
    replace_method(monkeypatch, ledger, "end_entry", raising(OSError("no redis")))

    with (
        wrapped_primitive(sandbox, "_destroy_compute", raising_once_done(SandboxError(_FAILED_ONCE_ENDED))),
        pytest.raises(SandboxError, match=_FAILED_ONCE_ENDED) as raised,
    ):
        await sandbox.sleep_session(session.id)

    assert any("OSError('no redis')" in note for note in raised.value.__notes__)
    monkeypatch.undo()
    assert await _peer(sandbox).recover_orphans() == []
    row = await row_of(sandbox)
    assert row is not None
    assert row.state == "running"


async def test_an_end_that_fails_leaves_the_entry_of_a_later_end_and_a_recovery_leaves_that_end_alone() -> None:
    sandbox, session = await _up()
    later, peer = _peer(sandbox), _peer(sandbox)
    later_entered, first_failed = asyncio.Event(), asyncio.Event()
    recovered: list[str] = []

    def _waits_for_the_first_to_fail(original: Primitive) -> Primitive:
        async def _run(*args: Any, **kwargs: Any) -> Any:
            later_entered.set()
            await park_until(first_failed)
            recovered.extend(await peer.recover_orphans())
            return await original(*args, **kwargs)

        return _run

    destroys: list[asyncio.Task[None]] = []

    def _ends_then_raises_once_the_later_end_entered(original: Primitive) -> Primitive:
        async def _run(*args: Any, **kwargs: Any) -> Any:
            await original(*args, **kwargs)
            destroys.append(asyncio.create_task(later.destroy_session(session.id, remove_workspace=False)))
            await wait_reached(later_entered, "the later end's stop of the compute")
            raise SandboxError(_FAILED_ONCE_ENDED)

        return _run

    with (
        wrapped_primitive(sandbox, "_destroy_compute", _ends_then_raises_once_the_later_end_entered),
        wrapped_primitive(later, "_destroy_compute", _waits_for_the_first_to_fail),
    ):
        with pytest.raises(SandboxError, match=_FAILED_ONCE_ENDED):
            await sandbox.sleep_session(session.id)
        first_failed.set()
        await destroys[0]

    assert recovered == []
    assert await row_of(sandbox) is None
    assert await kept_disks_recorded(sandbox)


@pytest.mark.parametrize("later_end", ["raises", "cancelled"])
@pytest.mark.parametrize("verb", ["sleep", "reap"])
async def test_a_later_end_that_fails_leaves_an_earlier_end_in_flight_to_finish_as_the_platform_s(
    verb: str, later_end: str
) -> None:
    sandbox, session = await _up(ttl_seconds=10)
    later, peer = _peer(sandbox), _peer(sandbox)
    first_ended, release, later_in = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _first_end() -> list[str]:
        if verb == "sleep":
            await sandbox.sleep_session(session.id)
            return [session.id]
        sandbox.clock += timedelta(seconds=10)
        return await sandbox.reap()

    with (
        wrapped_primitive(sandbox, "_destroy_compute", held(first_ended, release, done=True)),
        wrapped_primitive(
            later,
            "_destroy_compute",
            raising(SandboxError("the engine refused the delete")) if later_end == "raises" else unanswered(later_in),
        ),
    ):
        first = asyncio.create_task(_first_end())
        await wait_reached(first_ended, "the first end's stop of the compute")
        destroy = asyncio.create_task(later.destroy_session(session.id, remove_workspace=False))
        if later_end == "raises":
            with pytest.raises(SandboxError, match=r"^the engine refused the delete$"):
                await destroy
        else:
            await wait_reached(later_in, "the later end's stop of the compute")
            destroy.cancel()
            with pytest.raises(asyncio.CancelledError):
                await destroy
        recovered = await peer.recover_orphans()
        release.set()
        ended = await first

    assert recovered == []
    assert ended == [session.id]
    info = await session.info()
    assert (info.state, info.state_cause, info.state_detail) == ("asleep", "sleep", None)


@pytest.mark.parametrize(
    ("durability", "verb"),
    [("persistent", "sleep"), ("persistent", "reap"), ("persistent", "destroy"), ("ephemeral", "reap")],
)
async def test_an_end_whose_write_lands_leaves_no_entry_and_ends_none_after_it(
    durability: SandboxDurability, verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)
    ledger = sandbox.session_ledger
    replace_method(monkeypatch, ledger, "end_entry", raising(OSError("no redis")))

    if verb == "sleep":
        await sandbox.sleep_session(session.id)
    elif verb == "destroy":
        await sandbox.destroy_session(session.id)
    else:
        sandbox.clock += timedelta(seconds=10)
        assert await sandbox.reap() == [session.id]

    assert await stored_entries(sandbox._store, session.id) == {}
    if verb == "destroy" or durability == "ephemeral":
        assert await row_of(sandbox) is None
    else:
        info = await session.info()
        assert (info.state, info.state_cause) == ("asleep", "sleep")


async def test_an_end_whose_entry_lands_unanswered_ends_it_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, session = await _up()
    ledger = sandbox.session_ledger
    replace_method(monkeypatch, ledger, "begin_end", raising_once_done(OSError("no reply")))

    with pytest.raises(SandboxError, match=r"^no reply$"):
        await sandbox.sleep_session(session.id)

    monkeypatch.undo()
    assert await stored_entries(sandbox._store, session.id) == {}
    assert (await session.info()).state == "running"


# -- the destroy of a session being created --------------------------------------------------------


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, CreateOutcome.WAKE])
async def test_a_destroy_of_a_session_being_created_is_refused_and_ends_nothing(way: CreateOutcome) -> None:
    sandbox, row = await _creating(way)

    with pytest.raises(
        SandboxSessionBeingCreatedError, match=rf"^a session is being created on workspace {re.escape(KEY)}$"
    ):
        await sandbox.destroy_session(row.id)

    assert await row_of(sandbox) == row
    assert sandbox.acts == []


@pytest.mark.parametrize("listing", ["answers", "raises"])
async def test_a_destroy_of_a_session_being_created_is_refused_before_it_lists_the_provider(listing: str) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST)
    listings: list[object] = []

    def _counted(original: Primitive) -> Primitive:
        async def _list(*args: Any, **kwargs: Any) -> Any:
            listings.append(args)
            if listing == "raises":
                raise OSError("no listing")
            return await original(*args, **kwargs)

        return _list

    with wrapped_primitive(sandbox, "_list_objects", _counted), pytest.raises(SandboxSessionBeingCreatedError):
        await sandbox.destroy_session(row.id)

    assert listings == []
    assert await row_of(sandbox) == row


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, CreateOutcome.ADOPTION, CreateOutcome.WAKE])
@pytest.mark.parametrize("remove_workspace", [True, False])
async def test_a_destroy_of_a_lapsed_create_ends_the_compute_it_made_and_its_row(
    way: CreateOutcome, remove_workspace: bool
) -> None:
    sandbox, row = await _creating(way, lapsed=True)

    await sandbox.destroy_session(row.id, remove_workspace=remove_workspace)

    removed = [("remove disk", (KEY, "workspace")), ("remove disk", (KEY, "home"))] if remove_workspace else []
    assert sandbox.acts == [("destroy compute", "half-made"), *removed]
    assert sandbox.orphans == []
    assert await sandbox.session_ledger.list_rows() == []
    assert await kept_disks_recorded(sandbox) is not remove_workspace


async def test_a_destroy_of_a_lapsed_ephemeral_create_records_no_disks() -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, "ephemeral", lapsed=True)

    await sandbox.destroy_session(row.id)

    assert sandbox.acts == [("destroy compute", "half-made")]
    assert await sandbox.session_ledger.list_rows() == []
    assert not await kept_disks_recorded(sandbox)


async def test_a_destroy_of_a_lapsed_create_leaves_another_session_s_compute() -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    other = await sandbox.create_session(persistent_spec(workspace_key="other"))

    await sandbox.destroy_session(row.id)

    assert (await other.info()).state == "running"
    assert len(sandbox.objects_of("other")) == 1


@pytest.mark.parametrize(
    ("failure", "raised"), [(OSError("no answer"), SandboxError), (asyncio.CancelledError(), asyncio.CancelledError)]
)
async def test_a_destroy_of_a_lapsed_create_that_fails_leaves_the_row_and_the_disks_recorded(
    failure: BaseException, raised: type[BaseException]
) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)

    with wrapped_primitive(sandbox, "_remove_disk", raising(failure)), pytest.raises(raised):
        await sandbox.destroy_session(row.id)

    left = await row_of(sandbox)
    assert left is not None
    assert (left.id, left.state) == (row.id, "creating")
    assert await kept_disks_recorded(sandbox)


@pytest.mark.parametrize("failing", ["_list_objects", "_destroy_compute", "_remove_disk"])
async def test_a_destroy_of_a_lapsed_create_that_failed_can_be_run_again_at_once(failing: str) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)

    with wrapped_primitive(sandbox, failing, raising(OSError("no answer"))):
        for _ in range(2):
            with pytest.raises(SandboxError) as failed:
                await sandbox.destroy_session(row.id)
            assert not isinstance(failed.value, SandboxRefusedError)

    await sandbox.destroy_session(row.id)
    assert await row_of(sandbox) is None
    assert sandbox.orphans == []
    assert not await kept_disks_recorded(sandbox)


async def test_a_destroy_of_a_lapsed_create_that_comes_up_before_its_take_destroys_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ledger, claim = sandbox.session_ledger, Claim.new(_SHORT_SECONDS)
    assert (await ledger.take_for_create(a_creating_row(KEY, durability="ephemeral"), claim)).row is not None
    await asyncio.sleep(_PAST_SHORT_SECONDS)
    creating = await row_of(sandbox)
    assert creating is not None

    async def _comes_up() -> None:
        assert await ledger.write_running(
            replace(creating, state="running", provider_ref={"id": "up"}), claim, updated_at=ledger.stamp()
        )

    replace_method(monkeypatch, ledger, "take_lapsed_create", preceded_by(_comes_up))
    await sandbox.destroy_session(creating.id)

    assert await row_of(sandbox) is None
    assert ("destroy compute", "up") in sandbox.acts


async def test_a_destroy_of_a_lapsed_create_whose_compute_does_not_end_says_why() -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    refused = raising(SandboxError("the engine refused the delete: device busy"))

    with wrapped_primitive(sandbox, "_destroy_compute", refused), pytest.raises(SandboxActsFailedError) as failed:
        await sandbox.destroy_session(row.id)

    assert str(failed.value) == (
        f"the end of {row.id}: 1 act(s) failed; the first, the end of the compute "
        f'{{"id": "half-made"}} on workspace {KEY}: '
        "SandboxError('the engine refused the delete: device busy') (1 sub-exception)"
    )


async def test_a_destroy_of_a_lapsed_create_tries_each_compute_and_keeps_the_disks_under_one_that_stands() -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    sandbox.orphans.append(
        ListedCompute(workspace_key=KEY, durability="persistent", row_id=row.id, provider_ref={"id": "second"})
    )

    first_refuses = raising_on({"id": "half-made"}, OSError("no answer"))

    with wrapped_primitive(sandbox, "_destroy_compute", first_refuses), pytest.raises(SandboxActsFailedError):
        await sandbox.destroy_session(row.id)

    assert [compute.provider_ref["id"] for compute in sandbox.orphans] == ["half-made"]
    assert sandbox.acts == [("destroy compute", "second")]
    assert await kept_disks_recorded(sandbox)

    await sandbox.destroy_session(row.id)
    assert (await row_of(sandbox), sandbox.orphans) == (None, [])


@in_virtual_time
async def test_a_destroy_of_a_lapsed_create_slower_than_its_claim_keeps_it() -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    peer = _peer(sandbox)

    with (
        overridden_settings(sandbox, create_timeout_seconds=0.6),
        wrapped_primitive(sandbox, "_destroy_compute", delayed(1.2)),
    ):
        destroying = asyncio.create_task(sandbox.destroy_session(row.id))
        await asyncio.sleep(0.9)
        with pytest.raises(SandboxSessionBeingCreatedError):
            await peer.destroy_session(row.id)
        await destroying

    assert await row_of(sandbox) is None


@pytest.mark.parametrize("primitive", ["_list_objects", "_remove_disk"])
async def test_a_destroy_of_a_lapsed_create_cancelled_by_its_caller_leaves_the_row(primitive: str) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    reached = asyncio.Event()

    with wrapped_primitive(sandbox, primitive, unanswered(reached)):
        destroy = asyncio.create_task(sandbox.destroy_session(row.id))
        await wait_reached(reached, f"the destroy's {primitive}")
        destroy.cancel()
        with pytest.raises(asyncio.CancelledError):
            await destroy

    left = await row_of(sandbox)
    assert left is not None
    assert left.state == "creating"


@pytest.mark.parametrize("primitive", ["_list_objects", "_destroy_compute"])
async def test_a_destroy_of_a_lapsed_create_whose_claim_is_taken_leaves_the_row_to_its_new_holder(
    primitive: str,
) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    taker = Claim.new(60)

    async def _taken_by_another() -> None:
        async with sandbox._store.client() as redis:
            await cast("Any", redis.hset(sandbox._store.key("session", row.id), "claim_until", "0"))
        assert await sandbox.session_ledger.take_lapsed_create(row.id, taker) is LapsedTakeOutcome.TAKEN

    with (
        wrapped_primitive(sandbox, primitive, preceded_by(_taken_by_another)),
        pytest.raises(ClaimLostError),
    ):
        await sandbox.destroy_session(row.id, remove_workspace=False)

    held = await row_of(sandbox)
    assert held is not None
    assert (held.state, held.claim) == ("creating", taker.token)


async def test_a_destroy_of_a_lapsed_create_the_recovery_removes_first_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, row = await _creating(CreateOutcome.FIRST, lapsed=True)
    ledger = sandbox.session_ledger
    recover = preceded_by(lambda: _peer(sandbox).recover_orphans())
    replace_method(monkeypatch, ledger, "take_lapsed_create", recover)

    await sandbox.destroy_session(row.id)

    assert await ledger.list_rows() == []
    assert sandbox.acts == []


# -- the removal of a workspace ---------------------------------------------------------------------


async def test_the_removal_of_a_workspace_removes_its_kept_disks_and_their_record_and_is_idempotent() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, CreateOutcome.ADOPTION)
    assert await kept_disks_recorded(sandbox)

    for _ in range(2):
        await sandbox.remove_workspace(KEY)
        assert KEY not in sandbox._persistent
        assert not await kept_disks_recorded(sandbox)


@pytest.mark.parametrize("state", ["running", "asleep", "creating"])
async def test_the_removal_of_a_workspace_a_session_holds_is_refused_in_every_state(state: str) -> None:
    if state == "creating":
        sandbox, row = await _creating(CreateOutcome.WAKE)
        session_id = row.id
    else:
        sandbox, session = await _up()
        session_id = session.id
        if state == "asleep":
            await sandbox.sleep_session(session_id)
    acts = list(sandbox.acts)

    with pytest.raises(
        SandboxWorkspaceHeldBySessionError, match=rf"^workspace {re.escape(KEY)} is held by session {session_id}$"
    ):
        await sandbox.remove_workspace(KEY)

    assert sandbox.acts == acts
    assert KEY in sandbox._persistent


async def test_a_removal_that_fails_keeps_the_record_of_the_disks() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, CreateOutcome.ADOPTION)

    with wrapped_primitive(sandbox, "_remove_disk", raising(OSError("in use"))), pytest.raises(SandboxError):
        await sandbox.remove_workspace(KEY)

    assert await kept_disks_recorded(sandbox)


async def test_a_removal_a_create_overtakes_names_the_session_that_holds_the_workspace_now() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    row = a_creating_row(KEY)

    async def _create() -> None:
        await sandbox.session_ledger.take_for_create(row, Claim.new(60))

    with (
        wrapped_primitive(sandbox, "_remove_disk", preceded_by(_create)),
        pytest.raises(SandboxWorkspaceHeldBySessionError) as refused,
    ):
        await sandbox.remove_workspace(KEY)

    assert refused.value.session_id == row.id


# -- the end of a session that is given a command --------------------------------------------------


_COMMANDS: dict[str, Callable[[KitSandboxSession, float], Awaitable[object]]] = {
    "exec": lambda session, seconds: session.exec(["true"], timeout_seconds=seconds),
    "exec_start": lambda session, seconds: session.exec_start(["cat"], timeout_seconds=seconds),
}


@pytest.mark.parametrize("command", list(_COMMANDS.values()), ids=list(_COMMANDS))
@pytest.mark.parametrize("durability", ["persistent", "ephemeral"])
async def test_a_session_is_ended_as_idle_only_its_ttl_after_the_latest_moment_its_command_may_run_to(
    durability: SandboxDurability, command: Callable[[KitSandboxSession, float], Awaitable[object]]
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)
    await command(session, 1800)
    sandbox.clock += timedelta(seconds=1809)

    assert await sandbox.reap() == []

    sandbox.clock += timedelta(seconds=1)
    assert await sandbox.reap() == [session.id]


async def test_neither_a_touch_nor_a_shorter_command_brings_a_later_end_nearer() -> None:
    sandbox, session = await _up(ttl_seconds=10)
    end = sandbox.clock + timedelta(seconds=1810)
    await session.exec(["true"], timeout_seconds=1800)

    await session.touch()
    await session.exec(["true"], timeout_seconds=5)

    assert (await session.info()).expires_at == pytest.approx(end, abs=timedelta(seconds=1))


async def test_an_exec_with_no_deadline_leaves_the_session_s_end_and_a_touch_moves_it() -> None:
    sandbox, session = await _up(ttl_seconds=10)
    before = (await session.info()).expires_at
    sandbox.clock += timedelta(seconds=5)

    handle = await session.exec_start(["cat"], timeout_seconds=None)

    assert (await session.info()).expires_at == before
    await session.touch()
    assert (await session.info()).expires_at == sandbox.clock + timedelta(seconds=10)
    await handle.kill()


async def test_a_command_in_a_session_with_no_ttl_gives_it_no_end() -> None:
    _, session = await _up(ttl_seconds=None)
    await session.exec(["true"], timeout_seconds=5)
    assert (await session.info()).expires_at is None


@pytest.mark.parametrize("durability", ["persistent", "ephemeral"])
async def test_a_reap_begun_before_a_command_moved_the_end_does_not_go_on(
    durability: SandboxDurability, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)
    theirs = await _peer(sandbox).get_session(session.id)
    ledger = sandbox.session_ledger

    async def command() -> None:
        await theirs.exec(["true"], timeout_seconds=60)

    replace_method(monkeypatch, ledger, "begin_end", preceded_by(command))

    assert await sandbox.reap() == []

    assert _acts(sandbox, "destroy compute") == []
    assert (await session.info()).state == "running"


async def test_a_sleep_asked_for_ends_a_session_a_command_reached_since_its_row_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session = await _up(ttl_seconds=10)
    replace_method(monkeypatch, sandbox.session_ledger, "begin_end", preceded_by(session.touch))
    sandbox.clock += timedelta(seconds=5)

    await sandbox.sleep_session(session.id)

    assert (await session.info()).state == "asleep"


# -- the reap ---------------------------------------------------------------------------------------


async def test_a_reap_sleeps_an_expired_persistent_session() -> None:
    sandbox, session = await _up(ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)

    assert await sandbox.reap() == [session.id]

    info = await session.info()
    assert (info.state, info.state_cause) == ("asleep", "sleep")
    assert sandbox.objects_of(KEY) == []
    assert not await kept_disks_recorded(sandbox)
    woken = await sandbox.create_session(persistent_spec())
    assert (woken.id, await woken.get_file(KEPT_FILE)) == (session.id, b"kept")


async def test_a_reap_destroys_an_expired_ephemeral_session() -> None:
    sandbox, session = await _up("ephemeral", ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)

    assert await sandbox.reap() == [session.id]

    assert await row_of(sandbox) is None
    assert sandbox.objects_of(KEY) == []
    assert not await kept_disks_recorded(sandbox)


async def test_a_reap_acts_once_on_an_expired_session_and_never_on_an_asleep_one() -> None:
    sandbox, session = await _up(ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)
    assert await sandbox.reap() == [session.id]
    slept = await row_of(sandbox)
    sandbox.acts.clear()

    assert await sandbox.reap() == []

    assert await row_of(sandbox) == slept
    assert sandbox.acts == []


@pytest.mark.parametrize("ttl_seconds", [None, 1000])
async def test_a_reap_leaves_a_session_with_no_ttl_or_one_not_passed(ttl_seconds: int | None) -> None:
    sandbox, session = await _up(ttl_seconds=ttl_seconds)
    sandbox.clock += timedelta(seconds=999)

    assert await sandbox.reap() == []

    assert (await session.info()).state == "running"


async def test_a_reap_leaves_a_session_being_woken_whose_old_expiry_passed() -> None:
    sandbox, row = await _creating(CreateOutcome.WAKE)
    assert row.expires_at is not None
    sandbox.clock += timedelta(days=1)

    assert await sandbox.reap() == []

    assert await row_of(sandbox) == row
    assert sandbox.acts == []


@pytest.mark.parametrize("meanwhile", ["touched", "slept", "destroyed"])
async def test_a_reap_leaves_a_session_another_verb_reached_since_the_rows_were_read(
    meanwhile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, session = await _up(ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)
    peer = _peer(sandbox)
    act = {"touched": peer.touch_session, "slept": peer.sleep_session, "destroyed": peer.destroy_session}[meanwhile]
    ledger = sandbox.session_ledger
    replace_method(monkeypatch, ledger, "read_row", preceded_by(lambda: act(session.id)))

    assert await sandbox.reap() == []

    assert sandbox.acts == []


@pytest.mark.parametrize("durability", ["persistent", "ephemeral"])
async def test_two_reaps_at_once_name_an_expired_session_once(durability: SandboxDurability) -> None:
    sandbox, session = await _up(durability, ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)
    peer = _peer(sandbox)
    reaped_by_the_peer: list[str] = []

    async def _reap() -> None:
        reaped_by_the_peer.extend(await peer.reap())

    with wrapped_primitive(sandbox, "_destroy_compute", preceded_by(_reap)):
        assert await sandbox.reap() == []

    assert reaped_by_the_peer == [session.id]


async def test_a_reap_one_of_whose_ends_fails_leaves_that_session_to_the_next() -> None:
    sandbox, session = await _up(ttl_seconds=10)
    sandbox.clock += timedelta(seconds=10)

    with (
        wrapped_primitive(sandbox, "_destroy_compute", raising(OSError("no answer"))),
        pytest.raises(SandboxActsFailedError),
    ):
        await sandbox.reap()

    assert await sandbox.reap() == [session.id]


# -- a session whose wake failed once its running write had landed ------------------------------------


async def _failed_wake(monkeypatch: pytest.MonkeyPatch, **spec: object) -> tuple[FakeSandbox, str]:
    """A session put back ``asleep`` by a wake of ``spec`` whose running write landed and got no answer."""
    sandbox, asleep = await _asleep()

    with monkeypatch.context() as patch:
        replace_method(patch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))
        with pytest.raises(SandboxError, match="no reply"):
            await sandbox.create_session(persistent_spec(**spec))
    row = await row_of(sandbox)
    assert row is not None
    assert (row.id, row.state) == (asleep.id, "asleep")
    sandbox.acts.clear()
    return sandbox, asleep.id


async def test_after_such_a_wake_a_touch_goes_by_the_failed_wake_s_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, session_id = await _failed_wake(monkeypatch, ttl_seconds=50)

    await sandbox.touch_session(session_id)

    assert (await sandbox.session_info(session_id)).expires_at == sandbox.clock + timedelta(seconds=50)


async def test_after_such_a_wake_with_no_ttl_a_touch_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, session_id = await _failed_wake(monkeypatch, ttl_seconds=None)

    with pytest.raises(SandboxSessionHasNoTtlError):
        await sandbox.touch_session(session_id)


async def test_after_such_a_wake_a_sleep_does_nothing_and_the_next_wake_goes_by_its_own_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session_id = await _failed_wake(
        monkeypatch, image="img:2", ttl_seconds=None, home_path="/home/second", labels={"wake": "failed"}
    )

    await sandbox.sleep_session(session_id)
    assert sandbox.acts == []

    woken = await sandbox.create_session(persistent_spec(image="img:3", home_path="/home/third"))
    assert (woken.id, await woken.get_file(KEPT_FILE)) == (session_id, b"kept")
    row = await row_of(sandbox)
    assert row is not None
    assert (row.image, row.ttl_seconds, row.home_path, row.labels) == ("img:3", 300, "/home/third", {})
