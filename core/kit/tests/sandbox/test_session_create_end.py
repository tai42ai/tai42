"""The one end of a create that fails, is cancelled or loses its claim, at each step and on each way its key is found.

The end leaves no compute, keeps the disks, and leaves the key as the create's take found it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxCreateTakenOverError, SandboxError, SandboxWorkspaceHeldError

from tai42_kit.sandbox.claims import ClaimExitUnansweredError, ClaimLostError
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    followed_by,
    held,
    overridden_settings,
    preceded_by,
    raising,
    raising_once_done,
    recovered_beside,
    unanswered,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.ledger import ActOutcome, CreateOutcome, SessionRow
from tai42_kit.time_testing import in_virtual_time, park_until, wait_reached

from .fakes import FakeSandbox, FakeSandboxSession, session_spec
from .ledger_cases import stored_entries
from .replaced_method import Method, replace_method, sent_twice_once
from .session_ways import KEPT_FILE, KEY, arrange, kept_disks_recorded, persistent_spec, put_asleep, row_of

_EVERY_WAY = [CreateOutcome.FIRST, CreateOutcome.ADOPTION, CreateOutcome.WAKE]
# The steps of a create after its take: each by the object it is a method of, and whether the compute stands by then.
_STEPS: dict[str, tuple[Callable[[FakeSandbox], object], bool]] = {
    "_create_compute": (lambda sandbox: sandbox, False),
    "_session": (lambda sandbox: sandbox, True),
    "_exec": (lambda _sandbox: FakeSandboxSession, True),
    "_materialise_environment": (lambda sandbox: sandbox, True),
    "write_running": (lambda sandbox: sandbox.session_ledger, True),
}


async def _assert_left_as_found(sandbox: FakeSandbox, way: CreateOutcome, found: SessionRow | None) -> None:
    """No compute stands, the disks and their record do, and the key's row is the one ``way`` found."""
    assert sandbox.objects_of(KEY) == []
    assert await row_of(sandbox) == found
    assert "remove disk" not in {name for name, _ in sandbox.acts}
    assert await kept_disks_recorded(sandbox) is (way is not CreateOutcome.WAKE)
    if way is not CreateOutcome.FIRST:
        assert f"/ws/{KEY}/{KEPT_FILE}" in sandbox.disks_of(KEY)[0]


def _ends(sandbox: FakeSandbox) -> int:
    return [name for name, _ in sandbox.acts].count("destroy compute")


# -- a step that fails, or is cancelled ---------------------------------------------------------


@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize("step", list(_STEPS))
async def test_a_create_whose_step_raises_ends_its_compute_and_leaves_the_key_as_it_found_it(
    step: str, way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    owner, computed = _STEPS[step]
    failure = SandboxError("the step failed")
    with monkeypatch.context() as patch:
        replace_method(patch, owner(sandbox), step, raising(failure))
        with pytest.raises(SandboxError) as raised:
            await sandbox.create_session(persistent_spec())
    assert raised.value is failure
    assert not hasattr(failure, "__notes__")
    assert _ends(sandbox) == int(computed)
    await _assert_left_as_found(sandbox, way, found)


@in_virtual_time
@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize("step", list(_STEPS))
async def test_a_create_cancelled_at_a_step_ends_its_compute_and_leaves_the_key_as_it_found_it(
    step: str, way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    owner, computed = _STEPS[step]
    reached = asyncio.Event()
    with monkeypatch.context() as patch, overridden_settings(sandbox, create_timeout_seconds=0.2):
        replace_method(patch, owner(sandbox), step, unanswered(reached))
        create = asyncio.create_task(sandbox.create_session(persistent_spec()))
        await wait_reached(reached, step)
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create
    assert _ends(sandbox) == int(computed)
    await _assert_left_as_found(sandbox, way, found)


@pytest.mark.parametrize("step", ["_ensure_disks", "record_kept_disks"])
async def test_a_first_create_whose_disks_fail_leaves_no_row_and_no_compute(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    owner = sandbox if step == "_ensure_disks" else sandbox.session_ledger
    replace_method(monkeypatch, owner, step, raising(SandboxError("the step failed")))
    with pytest.raises(SandboxError, match=r"^the step failed$"):
        await sandbox.create_session(persistent_spec())
    assert await row_of(sandbox) is None
    assert sandbox.created_specs == []


async def test_an_ephemeral_create_that_fails_leaves_its_key_free(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with monkeypatch.context() as patch:
        replace_method(patch, sandbox, "_materialise_environment", raising(SandboxError("the step failed")))
        with pytest.raises(SandboxError, match=r"^the step failed$"):
            await sandbox.create_session(session_spec(workspace_key=KEY))
    assert sandbox.objects_of(KEY) == []
    assert not await kept_disks_recorded(sandbox)
    await sandbox.create_session(session_spec(workspace_key=KEY))


async def test_a_step_that_raises_no_sandbox_error_leaves_the_create_as_one_with_its_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    failure = OSError("the runtime does not answer")
    replace_method(monkeypatch, sandbox, "_create_compute", raising(failure))
    with pytest.raises(SandboxError, match=r"^the runtime does not answer$") as raised:
        await sandbox.create_session(persistent_spec())
    assert type(raised.value) is SandboxError
    assert raised.value.__cause__ is failure
    assert await row_of(sandbox) is None


# -- an end that fails --------------------------------------------------------------------------


@pytest.mark.parametrize("way", _EVERY_WAY)
async def test_an_end_whose_compute_does_not_end_frees_the_key_all_the_same_and_is_noted(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    with monkeypatch.context() as patch:
        replace_method(patch, sandbox, "_materialise_environment", raising(SandboxError("the step failed")))
        replace_method(patch, sandbox, "_destroy_compute", raising(OSError("no end")))
        with pytest.raises(SandboxError, match=r"^the step failed") as raised:
            await sandbox.create_session(persistent_spec())
    [note] = raised.value.__notes__
    assert note.startswith("the end of the create of sbx-")
    assert note.endswith(" failed: OSError('no end')")
    assert len(sandbox.objects_of(KEY)) == 1
    assert await row_of(sandbox) == found


async def test_an_end_whose_two_acts_fail_notes_both(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox, "_materialise_environment", raising(SandboxError("the step failed")))
    replace_method(monkeypatch, sandbox, "_destroy_compute", raising(OSError("no end")))
    replace_method(monkeypatch, sandbox.session_ledger, "remove_claimed", raising(OSError("no ledger")))
    with pytest.raises(SandboxError, match=r"^the step failed") as raised:
        await sandbox.create_session(persistent_spec())
    [note] = raised.value.__notes__
    assert "OSError('no end')" in note
    assert "OSError('no ledger')" in note


@in_virtual_time
async def test_an_end_that_never_answers_is_cut_at_the_create_timeout_and_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox, "_materialise_environment", raising(SandboxError("the step failed")))
    replace_method(monkeypatch, sandbox, "_destroy_compute", unanswered(asyncio.Event()))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with (
        overridden_settings(sandbox, create_timeout_seconds=0.2),
        pytest.raises(SandboxError, match=r"^the step failed") as raised,
    ):
        await sandbox.create_session(persistent_spec())
    assert loop.time() - started == pytest.approx(0.2)
    [note] = raised.value.__notes__
    assert note.endswith(" was cut at 0.2 s")


async def test_a_cancellation_during_the_end_lets_it_finish_and_is_raised_naming_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ending, go_on = asyncio.Event(), asyncio.Event()

    replace_method(monkeypatch, sandbox, "_materialise_environment", raising(SandboxError("the step failed")))
    replace_method(monkeypatch, sandbox, "_destroy_compute", held(ending, go_on))
    create = asyncio.create_task(sandbox.create_session(persistent_spec()))
    await wait_reached(ending, "the create's end")
    for _ in range(2):
        create.cancel()
        await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await create
    [note] = raised.value.__notes__
    assert note.endswith(" follows a failure: SandboxError('the step failed')")
    assert sandbox.objects_of(KEY) == []
    assert await row_of(sandbox) is None


# -- the take -----------------------------------------------------------------------------------


@pytest.mark.parametrize("way", _EVERY_WAY)
async def test_a_create_cancelled_while_its_take_lands_gives_the_key_back_and_makes_nothing(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    reached, go_on = asyncio.Event(), asyncio.Event()
    replace_method(monkeypatch, sandbox.session_ledger, "take_for_create", held(reached, go_on, done=True))
    create = asyncio.create_task(sandbox.create_session(persistent_spec()))
    await wait_reached(reached, "the take")
    create.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await create
    assert sandbox.acts == []
    assert await row_of(sandbox) == found


async def test_a_create_cancelled_while_its_take_is_refused_raises_the_cancellation_and_leaves_the_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(persistent_spec())
    holder = await row_of(sandbox)
    reached, go_on = asyncio.Event(), asyncio.Event()
    replace_method(monkeypatch, sandbox.session_ledger, "take_for_create", held(reached, go_on, done=True))
    create = asyncio.create_task(sandbox.create_session(persistent_spec()))
    await wait_reached(reached, "the take")
    create.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await create
    assert await row_of(sandbox) == holder
    assert len(sandbox.objects_of(KEY)) == 1


async def test_a_create_cancelled_while_its_take_fails_raises_the_cancellation_naming_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    reached, go_on = asyncio.Event(), asyncio.Event()

    async def _take(*_args: object) -> None:
        reached.set()
        await park_until(go_on)
        raise OSError("no ledger")

    monkeypatch.setattr(sandbox.session_ledger, "take_for_create", _take)
    create = asyncio.create_task(sandbox.create_session(persistent_spec()))
    await wait_reached(reached, "the take")
    create.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await create
    assert raised.value.__notes__ == [f"the take of workspace {KEY} failed: OSError('no ledger')"]


@pytest.mark.parametrize("way", _EVERY_WAY)
async def test_a_create_whose_landed_take_loses_its_answer_gives_the_key_back_and_raises(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    failure = SandboxError("no reply")
    with monkeypatch.context() as patch:
        replace_method(patch, sandbox.session_ledger, "take_for_create", raising_once_done(failure))
        with pytest.raises(SandboxError) as raised:
            await sandbox.create_session(persistent_spec())
    assert raised.value is failure
    assert sandbox.acts == []
    assert await row_of(sandbox) == found
    created = await sandbox.create_session(persistent_spec())
    assert (await created.info()).state == "running"
    if found is not None:
        assert created.id == found.id


@pytest.mark.parametrize("way", _EVERY_WAY)
async def test_a_create_whose_take_was_sent_twice_gives_the_key_back_and_names_the_lost_answer(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    replace_method(monkeypatch, sandbox.session_ledger, "take_for_create", sent_twice_once)
    with pytest.raises(SandboxError, match=f"^the answer of the take of workspace {KEY} was lost$"):
        await sandbox.create_session(persistent_spec())
    assert sandbox.acts == []
    assert await row_of(sandbox) == found


async def test_a_session_slept_just_before_the_take_that_lost_its_answer_is_put_back_as_slept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(persistent_spec())
    sleeping = preceded_by(lambda: sandbox.sleep_session(session.id))
    with monkeypatch.context() as patch:
        replace_method(
            patch,
            sandbox.session_ledger,
            "take_for_create",
            lambda original: sleeping(raising_once_done(SandboxError("no reply"))(original)),
        )
        with pytest.raises(SandboxError, match=r"^no reply$"):
            await sandbox.create_session(persistent_spec())
    row = await row_of(sandbox)
    assert row is not None
    assert (row.id, row.state, row.state_cause, row.state_detail, row.claim) == (
        session.id,
        "asleep",
        "sleep",
        None,
        None,
    )


@in_virtual_time
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_take_that_never_answers_ends_at_the_create_timeout(
    cancelled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    reached = asyncio.Event()
    replace_method(monkeypatch, sandbox.session_ledger, "take_for_create", unanswered(reached))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with overridden_settings(sandbox, create_timeout_seconds=0.2):
        create = asyncio.create_task(sandbox.create_session(persistent_spec()))
        await reached.wait()
        if cancelled:
            create.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create
        else:
            with pytest.raises(SandboxError, match=f"^the take of workspace {KEY} did not end within 0.2 s$"):
                await create
    assert loop.time() - started == pytest.approx(0.2)


# -- a claim that is lost -----------------------------------------------------------------------


async def _taken_by_another(sandbox: FakeSandbox) -> None:
    """Give the row of :data:`KEY` to another claimant."""
    row = await row_of(sandbox)
    assert row is not None
    async with sandbox._store.client() as redis:
        await redis.hset(sandbox.session_ledger._row_key(row.id), "claim", "another")  # pyright: ignore[reportGeneralTypeIssues]


@pytest.mark.parametrize("way", _EVERY_WAY)
async def test_a_create_whose_running_write_finds_another_claimant_ends_its_compute_and_leaves_the_row(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)
    replace_method(
        monkeypatch, sandbox.session_ledger, "write_running", preceded_by(lambda: _taken_by_another(sandbox))
    )
    with pytest.raises(
        SandboxCreateTakenOverError, match=f"^the create of workspace {KEY} was taken over by another worker$"
    ):
        await sandbox.create_session(persistent_spec())
    assert sandbox.objects_of(KEY) == []
    row = await row_of(sandbox)
    assert row is not None
    assert (row.state, row.claim) == ("creating", "another")


async def test_a_create_that_finds_another_claimant_once_its_disks_are_made_makes_no_compute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(
        monkeypatch, sandbox.session_ledger, "record_kept_disks", preceded_by(lambda: _taken_by_another(sandbox))
    )
    with pytest.raises(SandboxCreateTakenOverError):
        await sandbox.create_session(persistent_spec())
    assert sandbox.acts == [("make disk", (KEY, "workspace")), ("make disk", (KEY, "home"))]
    row = await row_of(sandbox)
    assert row is not None
    assert row.claim == "another"


@in_virtual_time
async def test_a_create_whose_claim_is_lost_while_it_works_stops_ends_its_compute_and_leaves_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    reached = asyncio.Event()
    replace_method(monkeypatch, sandbox, "_materialise_environment", unanswered(reached))
    with overridden_settings(sandbox, create_timeout_seconds=0.3):
        create = asyncio.create_task(sandbox.create_session(persistent_spec()))
        await reached.wait()
        await _taken_by_another(sandbox)
        with pytest.raises(ClaimLostError, match="was lost while its work ran"):
            await create
    assert sandbox.objects_of(KEY) == []
    row = await row_of(sandbox)
    assert row is not None
    assert (row.state, row.claim) == ("creating", "another")


# -- a running write with no answer --------------------------------------------------------------


@in_virtual_time
@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize("ending", ["raises", "never-answers", "is-cancelled"])
async def test_a_create_whose_landed_running_write_gives_no_answer_takes_the_session_down(
    ending: str, way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    reached = asyncio.Event()
    wrap = raising_once_done(SandboxError("no reply")) if ending == "raises" else unanswered(reached, done=True)
    raised = {
        "raises": SandboxError,
        "never-answers": ClaimExitUnansweredError,
        "is-cancelled": asyncio.CancelledError,
    }[ending]
    with monkeypatch.context() as patch, overridden_settings(sandbox, create_timeout_seconds=0.2):
        replace_method(patch, sandbox.session_ledger, "write_running", wrap)
        create = asyncio.create_task(sandbox.create_session(persistent_spec(image="img:2")))
        if ending == "is-cancelled":
            await wait_reached(reached, "the running write")
            create.cancel()
        with pytest.raises(raised):
            await create
    assert sandbox.objects_of(KEY) == []
    row = await row_of(sandbox)
    if way is CreateOutcome.WAKE:
        assert found is not None
        assert row is not None
        assert (row.id, row.state, row.claim) == (found.id, "asleep", None)
        assert (row.state_cause, row.state_detail) == (found.state_cause, found.state_detail)
    else:
        assert row is None
        assert await kept_disks_recorded(sandbox)
    assert (await (await sandbox.create_session(persistent_spec())).info()).state == "running"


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
async def test_a_create_cancelled_at_each_step_after_its_running_write_takes_the_session_down_or_returns_it(
    durability: str, hops: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())

    async def _cancelling() -> None:
        _cancel_after_hops(create, hops)

    replace_method(monkeypatch, sandbox.session_ledger, "write_running", followed_by(_cancelling))
    create = asyncio.create_task(sandbox.create_session(session_spec(workspace_key=KEY, durability=durability)))
    try:
        session = await create
    except asyncio.CancelledError:
        assert await row_of(sandbox) is None
        assert sandbox.objects_of(KEY) == []
    else:
        assert (await session.info()).state == "running"
        assert len(sandbox.objects_of(KEY)) == 1


async def test_an_ephemeral_create_whose_landed_running_write_gives_no_answer_leaves_its_key_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))
    with pytest.raises(SandboxError, match=r"^no reply$"):
        await sandbox.create_session(session_spec(workspace_key=KEY))
    assert await row_of(sandbox) is None
    assert sandbox.objects_of(KEY) == []
    assert not await kept_disks_recorded(sandbox)


def _landed_then(ending: str, create: Callable[[], asyncio.Task[Any]]) -> Callable[[Method], Method]:
    """A running write that lands, then is cancelled or loses its answer."""

    def _wrap(original: Method) -> Method:
        async def _write(*args: object, **kwargs: object) -> object:
            written = await original(*args, **kwargs)
            if ending == "lost-answer":
                raise SandboxError("no reply")
            create().cancel()
            await asyncio.sleep(0)
            return written

        return _write

    return _wrap


def _moving_at_each_read(sandbox: FakeSandbox) -> Callable[[], datetime]:
    """``sandbox``'s clock, a microsecond on at each read, so no two stamps are equal."""

    def _now() -> datetime:
        sandbox.clock += timedelta(microseconds=1)
        return sandbox.clock

    return _now


@pytest.mark.parametrize("way", [*_EVERY_WAY, "ephemeral"])
@pytest.mark.parametrize("ending", ["lost-answer", "cancelled"])
async def test_a_create_whose_landed_running_write_fails_is_no_lost_compute_to_a_peer_s_recovery(
    ending: str, way: CreateOutcome | str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way) if isinstance(way, CreateOutcome) else None
    monkeypatch.setattr(sandbox, "_now", _moving_at_each_read(sandbox))
    spec = session_spec(workspace_key=KEY) if way == "ephemeral" else persistent_spec(image="img:2")
    tasks: list[asyncio.Task[Any]] = []
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", _landed_then(ending, lambda: tasks[0]))

    async def _create() -> None:
        tasks.append(asyncio.create_task(sandbox.create_session(spec)))
        with pytest.raises(SandboxError if ending == "lost-answer" else asyncio.CancelledError):
            await tasks[0]

    recovered = await recovered_beside(sandbox, with_permissive_policy(sandbox.peer()), _create)

    assert recovered == []
    assert sandbox.objects_of(KEY) == []
    row = await row_of(sandbox)
    if way is CreateOutcome.WAKE:
        assert found is not None
        assert row is not None
        assert (row.id, row.state, row.claim) == (found.id, "asleep", None)
        assert (row.state_cause, row.state_detail) == (found.state_cause, found.state_detail)
    else:
        assert row is None
    monkeypatch.undo()
    if way != "ephemeral":
        assert (await (await sandbox.create_session(persistent_spec())).info()).state == "running"


async def test_a_create_whose_compute_end_takes_a_while_is_no_lost_compute_to_a_recovery_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))

    async def _create() -> None:
        with pytest.raises(SandboxError):
            await sandbox.create_session(persistent_spec())

    with wrapped_primitive(sandbox, "_destroy_compute", delayed(0.5)):
        recovered = await recovered_beside(sandbox, with_permissive_policy(sandbox.peer()), _create)

    assert recovered == []
    assert await row_of(sandbox) is None
    assert sandbox.objects_of(KEY) == []


async def test_a_create_whose_entry_on_its_landed_row_fails_ends_its_compute_and_frees_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))
    replace_method(monkeypatch, sandbox.session_ledger, "begin_end", raising(OSError("no entry")))

    with pytest.raises(SandboxError) as raised:
        await sandbox.create_session(persistent_spec())

    assert str(raised.value) == "no reply"
    [note] = raised.value.__notes__
    assert note.endswith(" failed: OSError('no entry')")
    assert sandbox.objects_of(KEY) == []
    assert await row_of(sandbox) is None
    assert await kept_disks_recorded(sandbox)


# The key's release, by the claim and, the claim gone with the landed write, by the row as read.
@pytest.mark.parametrize("failing", ["remove_claimed", "remove_ended"])
async def test_a_create_whose_release_of_its_landed_row_fails_leaves_no_entry_and_the_row_to_a_recovery(
    failing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))
    replace_method(monkeypatch, sandbox.session_ledger, failing, raising(OSError("no answer")))

    with pytest.raises(SandboxError):
        await sandbox.create_session(persistent_spec())
    monkeypatch.undo()

    row = await row_of(sandbox)
    assert row is not None
    assert row.state == "running"
    assert await stored_entries(sandbox._store, row.id) == {}
    assert sandbox.objects_of(KEY) == []
    [act] = await with_permissive_policy(sandbox.peer()).recover_orphans()
    assert act.startswith(f"the provider lists no compute for the running row {row.id} on workspace {KEY}")
    recovered = await row_of(sandbox)
    assert recovered is not None
    assert (recovered.state, recovered.state_cause) == ("asleep", "recovered")


async def test_a_create_whose_release_of_its_landed_row_writes_nothing_leaves_no_entry_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    replace_method(monkeypatch, sandbox.session_ledger, "write_running", raising_once_done(SandboxError("no reply")))
    monkeypatch.setattr(sandbox.session_ledger, "remove_ended", _answering(ActOutcome.CHANGED))

    with pytest.raises(SandboxError, match=r"^no reply$"):
        await sandbox.create_session(persistent_spec())
    monkeypatch.undo()

    row = await row_of(sandbox)
    assert row is not None
    assert row.state == "running"
    assert await stored_entries(sandbox._store, row.id) == {}
    assert sandbox.objects_of(KEY) == []
    [act] = await with_permissive_policy(sandbox.peer()).recover_orphans()
    assert act.startswith(f"the provider lists no compute for the running row {row.id} on workspace {KEY}")


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, CreateOutcome.WAKE])
async def test_a_create_whose_landed_row_is_touched_before_its_release_leaves_the_key_as_its_take_found_it(
    way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    ledger = sandbox.session_ledger
    landed: list[str] = []

    def _landed_unanswered(original: Method) -> Method:
        async def _write(row: SessionRow, *args: object, **kwargs: object) -> object:
            await original(row, *args, **kwargs)
            landed.append(row.id)
            raise SandboxError("no reply")

        return _write

    async def _touched() -> None:
        sandbox.clock += timedelta(seconds=1)
        await sandbox.touch_session(landed[0])

    replace_method(monkeypatch, ledger, "write_running", _landed_unanswered)
    with (
        wrapped_primitive(sandbox, "_destroy_compute", followed_by(_touched)),
        pytest.raises(SandboxError, match=r"^no reply$"),
    ):
        await sandbox.create_session(persistent_spec(ttl_seconds=60))
    monkeypatch.undo()

    assert sandbox.objects_of(KEY) == []
    row = await ledger.read_workspace_row(KEY)
    if way is CreateOutcome.WAKE:
        assert found is not None
        assert row is not None
        assert (row.id, row.state, row.claim) == (found.id, "asleep", None)
        assert (row.state_cause, row.state_detail) == (found.state_cause, found.state_detail)
        assert await stored_entries(sandbox._store, row.id) == {}
    else:
        assert row is None
        assert await kept_disks_recorded(sandbox)
    assert await with_permissive_policy(sandbox.peer()).recover_orphans() == []


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, CreateOutcome.WAKE])
@pytest.mark.parametrize("gap", ["before-its-read", "after-its-read"])
async def test_the_end_leaves_a_session_a_peer_slept_and_woke_in_its_gap_alone(
    gap: str, way: CreateOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)
    peer = with_permissive_policy(sandbox.peer())
    ledger = sandbox.session_ledger
    original_write, original_read = ledger.write_running, ledger.read_row
    written: list[str] = []
    woken: list[SessionRow | None] = []

    async def _sleep_and_wake(session_id: str) -> None:
        peer.clock += timedelta(seconds=1)
        await put_asleep(peer, session_id)
        await peer.create_session(persistent_spec())
        woken.append(await row_of(peer))

    async def _write_running(row: SessionRow, claim: Any, **kwargs: Any) -> bool:
        await original_write(row, claim, **kwargs)
        written.append(row.id)
        if gap == "before-its-read":
            await _sleep_and_wake(row.id)
        raise SandboxError("no reply")

    async def _read_row(row_id: str) -> SessionRow | None:
        read = await original_read(row_id)
        if gap == "after-its-read" and written and not woken:
            await _sleep_and_wake(row_id)
        return read

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "write_running", _write_running)
        patch.setattr(ledger, "read_row", _read_row)
        # The end destroys its own compute before its read: the peer's sleep in the later gap finds none.
        if gap == "after-its-read":
            patch.setattr(peer, "_destroy_compute", _answering(True))
        with pytest.raises(SandboxError, match=r"^no reply$"):
            await sandbox.create_session(persistent_spec())

    [left] = woken
    assert left is not None
    assert left.state == "running"
    assert await row_of(sandbox) == left
    assert [obj.provider_ref for obj in sandbox.objects_of(KEY)] == [left.provider_ref]


def _answering(answer: object) -> Method:
    async def _act(*_args: object, **_kwargs: object) -> object:
        return answer

    return _act


# -- two creates --------------------------------------------------------------------------------


async def test_a_create_met_by_another_s_bring_up_is_refused_and_leaves_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    peer = with_permissive_policy(sandbox.peer())
    reached, go_on = asyncio.Event(), asyncio.Event()
    replace_method(monkeypatch, sandbox, "_materialise_environment", held(reached, go_on, done=True))
    create = asyncio.create_task(sandbox.create_session(persistent_spec()))
    await wait_reached(reached, "the bring-up")
    before = await row_of(sandbox)
    with pytest.raises(SandboxWorkspaceHeldError):
        await peer.create_session(persistent_spec())
    assert before is not None
    after = await row_of(sandbox)
    assert after is not None
    assert replace(after, claim_until=None) == replace(before, claim_until=None)
    go_on.set()
    assert (await create).id == before.id
