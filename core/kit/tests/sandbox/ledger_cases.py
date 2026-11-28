"""The ledger's cases, each driven against a :class:`SessionLedger` on whichever Redis the caller binds.

Every change of a key is a server-side script fenced by the hold's token: a create's take on a
free key, the wake of a persistent ``asleep`` row and the refusal of every other held key; an
act's take conditional on the row it read, its create id among it; the release's three forms; the
abort that hands the key back as the take found it; the refresh conditional on the row's state
and create id; and the lapse of a hold nobody renews.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from tai42_kit.sandbox.claims import Hold, HoldKind, new_token
from tai42_kit.sandbox.ledger import SessionLedger, SessionRow, TakeOutcome

_TIMEOUT_MS = 60_000


def _row(key: str, *, holder: str, durability: str = "persistent") -> SessionRow:
    return SessionRow(
        id=f"sbx-{new_token()}",
        workspace_key=key,
        state="creating",
        durability=durability,  # pyright: ignore[reportArgumentType]
        state_cause=None,
        state_detail=None,
        image="img",
        cache_key=None,
        spec_digest="",
        ttl_seconds=60,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        home_path=None,
        holder=holder,
        create_id="",
        object_descriptor="",
        labels={"team": "x"},
    )


def _key(stem: str) -> str:
    return f"{stem}-{new_token()[:12]}"


async def _running(ledger: SessionLedger, key: str, *, durability: str = "persistent") -> SessionRow:
    claim = Hold(HoldKind.CREATE, new_token())
    row = _row(key, holder=claim.token, durability=durability)
    taken = await ledger.take_for_create(row, claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
    assert (taken.outcome, taken.found, taken.row_id) == (TakeOutcome.TAKEN, "new", row.id)
    assert await ledger.release(
        key,
        claim,
        row_id=row.id,
        mode="write",
        fields={"state": "running", "holder": None, "workspace_path": "/w", "create_id": claim.token},
    )
    running = await ledger.read_row(row.id)
    assert running is not None
    return running


async def a_create_on_a_free_key_writes_its_creating_row_and_its_claim(ledger: SessionLedger) -> None:
    key = _key("free")
    claim = Hold(HoldKind.CREATE, new_token())
    row = _row(key, holder=claim.token)
    taken = await ledger.take_for_create(row, claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
    assert taken.outcome is TakeOutcome.TAKEN
    read, hold = await ledger.read_key(key)
    assert read == row
    assert hold == claim


async def a_create_s_running_write_reads_back_as_the_row_it_wrote(ledger: SessionLedger) -> None:
    key = _key("whole")
    claim = Hold(HoldKind.CREATE, new_token())
    row = _row(key, holder=claim.token)
    await ledger.take_for_create(row, claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
    running = SessionRow(
        **{
            **row.__dict__,
            "state": "running",
            "holder": "",
            "workspace_path": "/w",
            "expires_at": "2020-01-01T00:01:00+00:00",
            "create_id": claim.token,
            "object_descriptor": f"obj-{new_token()}",
        }
    )
    assert await ledger.release(key, claim, row_id=row.id, mode="write", fields=running.to_hash())
    assert await ledger.read_row(row.id) == running


async def two_creates_on_one_free_key_leave_one_row(ledger: SessionLedger) -> None:
    key = _key("race")
    claims = [Hold(HoldKind.CREATE, new_token()) for _ in range(2)]
    results = await asyncio.gather(
        *(
            ledger.take_for_create(_row(key, holder=claim.token), claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
            for claim in claims
        )
    )
    assert sorted(result.outcome for result in results) == [TakeOutcome.HELD, TakeOutcome.TAKEN]
    held = next(result for result in results if result.outcome is TakeOutcome.HELD)
    assert Hold.decode(held.replaced).kind is HoldKind.CREATE
    assert len([row for row in await ledger.list_rows() if row.workspace_key == key]) == 1


async def a_create_over_a_running_row_reads_its_state_and_takes_nothing(ledger: SessionLedger) -> None:
    key = _key("up")
    running = await _running(ledger, key)
    claim = Hold(HoldKind.CREATE, new_token())
    taken = await ledger.take_for_create(_row(key, holder=claim.token), claim, timeout_ms=_TIMEOUT_MS, may_wake=True)
    assert (taken.outcome, taken.found, taken.row_id) == (TakeOutcome.CHANGED, "running", running.id)
    assert await ledger.read_hold(key) is None


async def the_wake_of_a_persistent_asleep_row_clears_its_cause_and_an_abort_writes_it_back(
    ledger: SessionLedger,
) -> None:
    key = _key("wake")
    running = await _running(ledger, key)
    act = Hold(HoldKind.ACT, new_token())
    assert (await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=running, over=())).outcome is TakeOutcome.TAKEN
    fields: dict[str, object] = {"state": "asleep", "state_cause": "recovered", "state_detail": "no object"}
    assert await ledger.release(key, act, row_id=running.id, mode="write", fields=fields)

    claim = Hold(HoldKind.CREATE, new_token())
    taken = await ledger.take_for_create(_row(key, holder=claim.token), claim, timeout_ms=_TIMEOUT_MS, may_wake=True)
    assert (taken.found, taken.row_id) == ("wake", running.id)
    assert (taken.cleared_cause, taken.cleared_detail) == ("recovered", "no object")
    woken = await ledger.read_row(running.id)
    assert woken is not None
    assert (woken.state, woken.holder, woken.state_cause, woken.state_detail) == ("creating", claim.token, None, None)

    back: dict[str, object] = {
        "state": "asleep",
        "holder": "",
        "state_cause": taken.cleared_cause,
        "state_detail": taken.cleared_detail,
    }
    assert await ledger.abort(key, taken, row_id=running.id, mode="write", fields=back)
    asleep = await ledger.read_row(running.id)
    assert asleep is not None
    assert (asleep.state, asleep.holder, asleep.state_cause, asleep.state_detail) == (
        "asleep",
        "",
        "recovered",
        "no object",
    )
    assert await ledger.read_hold(key) is None


async def an_ephemeral_asleep_row_is_never_woken(ledger: SessionLedger) -> None:
    key = _key("eph")
    running = await _running(ledger, key, durability="ephemeral")
    act = Hold(HoldKind.ACT, new_token())
    await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=running, over=())
    await ledger.release(key, act, row_id=running.id, mode="write", fields={"state": "asleep", "state_cause": "sleep"})
    claim = Hold(HoldKind.CREATE, new_token())
    taken = await ledger.take_for_create(_row(key, holder=claim.token), claim, timeout_ms=_TIMEOUT_MS, may_wake=True)
    assert (taken.outcome, taken.found) == (TakeOutcome.CHANGED, "asleep")


async def an_act_s_take_holds_the_key_only_on_the_row_it_read(ledger: SessionLedger) -> None:
    key = _key("act")
    running = await _running(ledger, key)
    first = Hold(HoldKind.ACT, new_token())
    assert (await ledger.take(key, first, timeout_ms=_TIMEOUT_MS, row=running, over=())).outcome is TakeOutcome.TAKEN
    second = await ledger.take(key, Hold(HoldKind.ACT, new_token()), timeout_ms=_TIMEOUT_MS, row=running, over=())
    assert second.outcome is TakeOutcome.HELD
    assert await ledger.release(key, first, row_id=running.id, mode="keep")

    moved = SessionRow(**{**running.__dict__, "state": "asleep"})
    changed = await ledger.take(key, Hold(HoldKind.ACT, new_token()), timeout_ms=_TIMEOUT_MS, row=moved, over=())
    assert changed.outcome is TakeOutcome.CHANGED
    bare = await ledger.take(key, Hold(HoldKind.ACT, new_token()), timeout_ms=_TIMEOUT_MS, row=None, over=())
    assert (bare.outcome, bare.replaced) == (TakeOutcome.ROW, running.id)


async def a_take_and_a_refresh_on_a_row_brought_up_again_since_it_was_read_find_it_changed(
    ledger: SessionLedger,
) -> None:
    key = _key("again")
    running = await _running(ledger, key)
    act = Hold(HoldKind.ACT, new_token())
    assert (await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=running, over=())).outcome is TakeOutcome.TAKEN
    await ledger.release(key, act, row_id=running.id, mode="write", fields={"state": "asleep", "state_cause": "sleep"})
    claim = Hold(HoldKind.CREATE, new_token())
    taken = await ledger.take_for_create(_row(key, holder=claim.token), claim, timeout_ms=_TIMEOUT_MS, may_wake=True)
    assert (taken.found, taken.row_id) == ("wake", running.id)
    woken: dict[str, object] = {"state": "running", "holder": None, "state_cause": None, "create_id": claim.token}
    assert await ledger.release(key, claim, row_id=running.id, mode="write", fields=woken)
    again = await ledger.read_row(running.id)
    assert again is not None
    assert (again.state, again.holder, again.created_at) == (running.state, running.holder, running.created_at)

    stale = await ledger.take(key, Hold(HoldKind.ACT, new_token()), timeout_ms=_TIMEOUT_MS, row=running, over=())
    assert stale.outcome is TakeOutcome.CHANGED
    assert await ledger.refresh(running, state="running", name="expires_at", value="x") == "gone"
    assert await ledger.read_hold(key) is None


async def a_take_conditional_on_expires_at_fails_where_a_touch_moved_it(ledger: SessionLedger) -> None:
    key = _key("reap")
    running = await _running(ledger, key)
    assert await ledger.refresh(running, state="running", name="expires_at", value="2020-01-02T00:00:00+00:00") == "ok"
    taken = await ledger.take(
        key,
        Hold(HoldKind.ACT, new_token()),
        timeout_ms=_TIMEOUT_MS,
        row=running,
        over=(),
        expires_at=running.expires_at,
        check_expires_at=True,
    )
    assert taken.outcome is TakeOutcome.CHANGED


async def a_release_is_fenced_by_the_releaser_s_token(ledger: SessionLedger) -> None:
    key = _key("fence")
    running = await _running(ledger, key)
    act = Hold(HoldKind.ACT, new_token())
    await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=running, over=())
    stranger = Hold(HoldKind.ACT, new_token())
    assert not await ledger.release(key, stranger, row_id=running.id, mode="remove")
    assert await ledger.read_row(running.id) is not None
    assert await ledger.release(key, act, row_id=running.id, mode="remove")
    assert await ledger.read_key(key) == (None, None)
    assert running.id not in {row.id for row in await ledger.list_rows()}


async def a_failed_create_s_abort_removes_its_row_and_frees_the_key(ledger: SessionLedger) -> None:
    key = _key("abort")
    claim = Hold(HoldKind.CREATE, new_token())
    row = _row(key, holder=claim.token)
    taken = await ledger.take_for_create(row, claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
    assert await ledger.abort(key, taken, row_id=row.id, mode="remove")
    assert await ledger.read_key(key) == (None, None)


async def an_abort_over_a_taken_claim_puts_the_claim_back_with_its_expiry(ledger: SessionLedger) -> None:
    key = _key("over")
    claim = Hold(HoldKind.CREATE, new_token())
    row = _row(key, holder=claim.token)
    await ledger.take_for_create(row, claim, timeout_ms=_TIMEOUT_MS, may_wake=False)
    act = Hold(HoldKind.ACT, new_token())
    taken = await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=row, over=(HoldKind.CREATE,))
    assert (taken.outcome, taken.replaced) == (TakeOutcome.TAKEN, claim.encode())
    assert taken.replaced_expire_at_ms > 0
    assert await ledger.abort(key, taken, row_id=row.id, mode="keep")
    assert await ledger.read_hold(key) == claim


async def a_refresh_writes_a_running_row_waits_on_a_hold_and_refuses_another_state(ledger: SessionLedger) -> None:
    key = _key("touch")
    running = await _running(ledger, key)
    act = Hold(HoldKind.ACT, new_token())
    await ledger.take(key, act, timeout_ms=_TIMEOUT_MS, row=running, over=())
    assert await ledger.refresh(running, state="running", name="expires_at", value="x") == "wait"
    await ledger.release(key, act, row_id=running.id, mode="write", fields={"state": "asleep", "state_cause": "sleep"})
    assert await ledger.refresh(running, state="running", name="expires_at", value="x") == "gone"


async def a_hold_nobody_renews_lapses_and_its_holder_s_renewal_finds_it_lost(ledger: SessionLedger) -> None:
    key = _key("lapse")
    running = await _running(ledger, key)
    act = Hold(HoldKind.ACT, new_token())
    await ledger.take(key, act, timeout_ms=100, row=running, over=())
    assert await ledger.renew(key, act, timeout_ms=100) == "held"
    await asyncio.sleep(0.3)
    assert await ledger.read_hold(key) is None
    assert await ledger.renew(key, act, timeout_ms=100) == "lost"
    assert not await ledger.release(key, act, row_id=running.id, mode="keep")


LEDGER_CASES: tuple[Callable[[SessionLedger], Awaitable[None]], ...] = (
    a_create_on_a_free_key_writes_its_creating_row_and_its_claim,
    a_create_s_running_write_reads_back_as_the_row_it_wrote,
    two_creates_on_one_free_key_leave_one_row,
    a_create_over_a_running_row_reads_its_state_and_takes_nothing,
    the_wake_of_a_persistent_asleep_row_clears_its_cause_and_an_abort_writes_it_back,
    an_ephemeral_asleep_row_is_never_woken,
    an_act_s_take_holds_the_key_only_on_the_row_it_read,
    a_take_and_a_refresh_on_a_row_brought_up_again_since_it_was_read_find_it_changed,
    a_take_conditional_on_expires_at_fails_where_a_touch_moved_it,
    a_release_is_fenced_by_the_releaser_s_token,
    a_failed_create_s_abort_removes_its_row_and_frees_the_key,
    an_abort_over_a_taken_claim_puts_the_claim_back_with_its_expiry,
    a_refresh_writes_a_running_row_waits_on_a_hold_and_refuses_another_state,
    a_hold_nobody_renews_lapses_and_its_holder_s_renewal_finds_it_lost,
)
