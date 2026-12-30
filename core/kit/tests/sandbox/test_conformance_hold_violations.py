"""The checks on a key another act holds have teeth: each FAILS loudly against a provider that breaks
exactly the property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_holds` against deliberately
non-conformant fakes: one that refuses a create over a held key with another text or creates it on
another key, keeps a compute too many, wakes a session as another row, drops a session's expiry,
reaps what a touch moved or reaps nothing, reports a touch on a gone row or an unmade one done,
leaves a session being created unrefused, reports a failed act done, raises another failure for it
or drops its row, ends a create under way, writes no entry for an end of a compute, ends another
end's entry with its own, or leaves removed disks recorded kept.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, cast

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox import (
    ClaimRenewal,
    KitSandboxSession,
    ListedCompute,
    ManagedSandbox,
    ProviderRef,
    ReadyEnvironment,
    SandboxConformanceConfig,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_holds import (
    check_a_destroy_overtaken_by_one_that_keeps_the_disks,
    check_a_destroy_whose_primitive_raises,
    check_a_key_of_the_other_durability,
    check_a_reap_and_a_recovery_on_one_key,
    check_a_recovery_and_a_create_on_one_key,
    check_a_remove_workspace_whose_primitive_raises,
    check_a_sleep_and_a_recovery_beside_a_destroy_that_fails,
    check_a_sleep_and_a_recovery_on_one_key,
    check_a_sleep_whose_primitive_raises,
    check_a_slept_row_woken_on_another_worker,
    check_acts_on_a_key_being_created,
    check_an_ephemeral_create_over_durable_disks,
    check_create_over_a_running_key,
    check_touch_against_a_destroy,
    check_touch_against_a_reap,
    check_touch_against_a_sleep,
    check_two_creates_on_one_new_key,
    check_two_wakes_of_one_asleep_row,
)
from tai42_kit.sandbox.ledger import ActOutcome, SessionRow
from tai42_kit.time_testing import in_virtual_time

from .broken_fakes import (
    CreateEndingRecoverySandbox,
    FailureSwallowingSandbox,
    KeyMovingSandbox,
    NeverSleepingSandbox,
    RowDroppingSandbox,
)
from .fakes import EveryRowReapingSandbox, ExpiryDroppingSandbox, FakeSandbox, NothingReapingSandbox, fake_config

type _Check = Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]]


class _OtherKeyNamingSandbox(FakeSandbox):
    """A provider whose refusal of a create over a held key names another key."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxWorkspaceHeldError as refused:
            raise SandboxWorkspaceHeldError("conf-other") from refused


class _DoubleComputeSandbox(FakeSandbox):
    """A provider whose create leaves a second compute of the session standing."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        ref = await super()._create_compute(row, spec, way_host_addresses, environment, renew)
        self.orphans.append(
            ListedCompute(
                workspace_key=row.workspace_key,
                durability=spec.durability,
                row_id=row.id,
                provider_ref={"id": f"{ref['id']}-second"},
            )
        )
        return ref


class _AnewWakingSandbox(FakeSandbox):
    """A provider whose create over an asleep row starts a session of its own over the row's disks."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        row = await self.session_ledger.read_workspace_row(str(spec.workspace_key))
        if row is not None and row.state == "asleep":
            await self.destroy_session(row.id, remove_workspace=False)
        return await super().create_session(spec)


class _GoneTouchSandbox(FakeSandbox):
    """A provider whose touch of a gone row reports done."""

    async def touch_session(self, session_id: str) -> None:
        try:
            await super().touch_session(session_id)
        except SandboxSessionNotFoundError:
            return


class _AsleepTouchIgnoringSandbox(FakeSandbox):
    """A provider whose touch of an ``asleep`` session moves nothing."""

    async def touch_session(self, session_id: str) -> None:
        if (await self.read_session(session_id)).state != "asleep":
            await super().touch_session(session_id)


class _FailureReplacingSleepSandbox(FakeSandbox):
    """A provider whose sleep raises a failure of its own in place of its primitive's."""

    async def sleep_session(self, session_id: str) -> None:
        try:
            await super().sleep_session(session_id)
        except SandboxError:
            raise SandboxError("the sleep failed") from None


class _EveryRowTellingSandbox(FakeSandbox):
    """A provider whose recovery tells of an act on every row."""

    async def recover_orphans(self) -> list[str]:
        acts = await super().recover_orphans()
        return [*acts, *(f"slept {row.workspace_key}" for row in await self.session_ledger.list_rows())]


class _EveryEntryEndingSandbox(FakeSandbox):
    """A provider whose end of one end's entry on a row ends every end's entry there."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        store = self._store

        async def _end_every_entry(row_id: str, _token: str) -> bool:
            async with store.client() as redis:
                row = store.key("session", row_id)
                entries = [name for name in await cast("Any", redis.hkeys(row)) if name.startswith("ending:")]
                if entries:
                    await cast("Any", redis.hdel(row, *entries))
            return bool(entries)

        setattr(self.session_ledger, "end_entry", _end_every_entry)  # noqa: B010


async def _drive(check: _Check, sandbox: FakeSandbox) -> None:
    await check(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_held_key_s_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create over a running key does not carry the contract's text"):
        await _drive(check_create_over_a_running_key, _OtherKeyNamingSandbox())


@pytest.mark.parametrize(
    ("check", "what"),
    [
        (check_create_over_a_running_key, "a create over a running key"),
        (check_a_key_of_the_other_durability, "a create of an ephemeral session over a running persistent key"),
        (check_acts_on_a_key_being_created, "a create over a key being created"),
        (check_an_ephemeral_create_over_durable_disks, "an ephemeral create over an asleep session"),
    ],
)
async def test_a_create_over_a_held_key_that_is_not_refused_is_caught(check: _Check, what: str) -> None:
    with pytest.raises(AssertionError, match=f"^{what} was not refused$"):
        await _drive(check, KeyMovingSandbox())


async def test_a_sleep_of_a_session_being_created_that_is_not_refused_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^a sleep of a session being created was not refused$"):
        await _drive(check_acts_on_a_key_being_created, NeverSleepingSandbox())


class _SlowCreateSandbox(FakeSandbox):
    """A provider whose create of a compute takes ten minutes."""

    async def _create_compute(self, *args: Any, **kwargs: Any) -> ProviderRef:
        await asyncio.sleep(600)
        return await super()._create_compute(*args, **kwargs)


@in_virtual_time
async def test_a_provider_whose_create_takes_minutes_passes_the_acts_on_a_key_being_created() -> None:
    await _drive(check_acts_on_a_key_being_created, _SlowCreateSandbox())


@pytest.mark.parametrize(
    ("check", "found"), [(check_two_creates_on_one_new_key, "new"), (check_two_wakes_of_one_asleep_row, "asleep")]
)
async def test_two_creates_at_once_that_each_make_a_session_are_caught(check: _Check, found: str) -> None:
    with pytest.raises(AssertionError, match=f"two creates on one {found} key did not make one session and one"):
        await _drive(check, KeyMovingSandbox())


@pytest.mark.parametrize(
    ("check", "found"), [(check_two_creates_on_one_new_key, "new"), (check_two_wakes_of_one_asleep_row, "asleep")]
)
async def test_two_creates_at_once_that_leave_two_computes_are_caught(check: _Check, found: str) -> None:
    with pytest.raises(AssertionError, match=f"two creates on one {found} key did not leave one row and its one"):
        await _drive(check, _DoubleComputeSandbox())


async def test_a_wake_on_another_worker_that_is_another_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a wake on another worker did not take the slept row"):
        await _drive(check_a_slept_row_woken_on_another_worker, _AnewWakingSandbox())


async def test_a_reap_of_a_row_a_touch_had_just_moved_is_caught() -> None:
    with pytest.raises(AssertionError, match="a reap ended a row a touch had just moved"):
        await _drive(check_touch_against_a_reap, EveryRowReapingSandbox())


async def test_a_reap_that_ends_no_expired_session_is_caught() -> None:
    with pytest.raises(AssertionError, match="an expired session was not reaped"):
        await _drive(check_touch_against_a_reap, NothingReapingSandbox())


@pytest.mark.parametrize("check", [check_touch_against_a_reap, check_touch_against_a_destroy])
async def test_a_touch_on_a_gone_row_reported_done_is_caught(check: _Check) -> None:
    with pytest.raises(AssertionError, match=r"^a touch on a gone session was not refused$"):
        await _drive(check, _GoneTouchSandbox())


async def test_a_touch_of_a_slept_session_that_moves_nothing_is_caught() -> None:
    with pytest.raises(AssertionError, match="a touch of a slept session did not extend its expires_at"):
        await _drive(check_touch_against_a_sleep, _AsleepTouchIgnoringSandbox())


@pytest.mark.parametrize(
    ("check", "act"),
    [
        (check_a_destroy_whose_primitive_raises, "a destroy"),
        (check_a_sleep_whose_primitive_raises, "a sleep"),
        (check_a_remove_workspace_whose_primitive_raises, "a remove_workspace"),
    ],
)
async def test_an_act_whose_primitive_raised_reported_done_is_caught(check: _Check, act: str) -> None:
    with pytest.raises(AssertionError, match=f"^{act} whose primitive raised reported done$"):
        await _drive(check, FailureSwallowingSandbox())


async def test_a_sleep_whose_primitive_raised_raising_another_failure_fails_the_check_with_it() -> None:
    with pytest.raises(SandboxError, match=r"^the sleep failed$"):
        await _drive(check_a_sleep_whose_primitive_raises, _FailureReplacingSleepSandbox())


async def test_a_failed_sleep_that_drops_its_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a sleep whose primitive raised did not leave workspace conf-fail-sleep"):
        await _drive(check_a_sleep_whose_primitive_raises, RowDroppingSandbox())


async def test_a_recovery_that_ends_a_create_under_way_is_caught() -> None:
    with pytest.raises(AssertionError, match="a recovery acted on a create in flight"):
        await _drive(check_a_recovery_and_a_create_on_one_key, CreateEndingRecoverySandbox())


# An end's entry answered as written that the ledger never stored.
_ENTRY_WRITTEN = ActOutcome.WRITTEN


def _ledger_answering(sandbox: FakeSandbox, write: str, answer: object) -> FakeSandbox:
    """``sandbox`` with the ledger's ``write`` answering ``answer`` and writing nothing."""

    async def _answer(*_args: object, **_kwargs: object) -> object:
        return answer

    setattr(sandbox.session_ledger, write, _answer)
    return sandbox


async def test_a_sleep_that_writes_no_entry_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session slept during a recovery does not read as slept"):
        await _drive(
            check_a_sleep_and_a_recovery_on_one_key,
            _ledger_answering(FakeSandbox(), "begin_end", _ENTRY_WRITTEN),
        )


async def test_a_reap_that_writes_no_entry_is_caught() -> None:
    with pytest.raises(AssertionError, match="a reap during a recovery did not name the session it ended"):
        await _drive(
            check_a_reap_and_a_recovery_on_one_key, _ledger_answering(FakeSandbox(), "begin_end", _ENTRY_WRITTEN)
        )


@pytest.mark.parametrize(
    "check",
    [
        check_a_sleep_and_a_recovery_on_one_key,
        check_a_reap_and_a_recovery_on_one_key,
        check_a_sleep_and_a_recovery_beside_a_destroy_that_fails,
    ],
)
async def test_a_recovery_that_tells_of_a_session_a_verb_is_ending_is_caught(check: _Check) -> None:
    with pytest.raises(AssertionError, match="a recovery acted on a session being"):
        await _drive(check, _EveryRowTellingSandbox())


async def test_an_end_whose_failure_ends_another_end_s_entry_is_caught() -> None:
    with pytest.raises(
        AssertionError, match="a session slept beside a failed destroy and a recovery does not read as slept"
    ):
        await _drive(check_a_sleep_and_a_recovery_beside_a_destroy_that_fails, _EveryEntryEndingSandbox())


async def test_a_destroy_that_leaves_removed_disks_recorded_kept_is_caught() -> None:
    with pytest.raises(AssertionError, match="a destroy overtaken by one that keeps the disks left workspace"):
        await _drive(
            check_a_destroy_overtaken_by_one_that_keeps_the_disks,
            _ledger_answering(FakeSandbox(), "clear_kept_disks", None),
        )


async def test_a_session_whose_info_carries_no_expiry_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session with a TTL has no expires_at"):
        await _drive(check_touch_against_a_reap, ExpiryDroppingSandbox())
