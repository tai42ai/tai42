"""The refusal checks have teeth: each FAILS loudly against a provider that breaks exactly the
refusal or failure it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_refusals` against deliberately
non-conformant fakes: one that refuses with another text or another class, takes a spec it cannot
honour or fails it instead of refusing, reaps a session with no TTL, drops a session's expiry, runs
on in a slept session, refuses a failed primitive, raises another failure for it or lets its own
error out as it is, or reports a reap whose end failed done.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxRefusedError,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import KitSandboxSession, ManagedSandbox, SandboxConformanceConfig
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_refusals import (
    check_an_act_on_an_asleep_session,
    check_failures,
    check_refusals,
)

from .broken_fakes import FailureSwallowingSandbox, NeverSleepingSandbox
from .fakes import (
    EveryRowReapingSandbox,
    ExpiryDroppingSandbox,
    FakeSandbox,
    fake_config,
    session_spec,
)


class _OtherTextSandbox(FakeSandbox):
    """A provider whose refusal of a gone session carries another text."""

    async def get_session(self, session_id: str) -> KitSandboxSession:
        raise SandboxSessionNotFoundError("sbx-other")


class _OtherClassSandbox(FakeSandbox):
    """A provider whose refusal of a gone session is of no class of its own."""

    async def get_session(self, session_id: str) -> KitSandboxSession:
        raise SandboxRefusedError(f"sandbox session {session_id!r} not found")


class _CapFailingSandbox(FakeSandbox):
    """A provider that fails a spec with caps it cannot enforce instead of refusing it."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if spec.cpu is not None:
            raise SandboxError("the caps could not be applied")
        return await super().create_session(spec)


class _FailureRefusingSandbox(FakeSandbox):
    """A provider that turns a create's failure into a refusal."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxRefusedError:
            raise
        except SandboxError as failed:
            raise SandboxSpecRejectedError(str(failed)) from failed


class _FailureReplacingSandbox(FakeSandbox):
    """A provider that raises a failure of its own in place of a create's failure."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxRefusedError:
            raise
        except SandboxError as failed:
            raise SandboxError("the create failed") from failed.__cause__


class _OwnErrorLeakingSandbox(FakeSandbox):
    """A provider whose create lets an error of its own out as it is."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxError as failed:
            if isinstance(failed.__cause__, RuntimeError):
                raise failed.__cause__ from None
            raise


type _Check = Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]]


async def _drive(check: _Check, sandbox: FakeSandbox) -> None:
    config = fake_config(sandbox, reject_specs=[session_spec(workspace_key="capped", cpu=1.0)])
    await check(with_permissive_policy(sandbox), config)


async def test_a_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(AssertionError, match="the refusal of a gone session does not carry the contract's text"):
        await _drive(check_refusals, _OtherTextSandbox())


async def test_a_spec_the_provider_cannot_honour_but_takes_is_caught() -> None:
    with pytest.raises(AssertionError, match="a facet the provider cannot honour was not refused"):
        await _drive(check_refusals, FakeSandbox(reject_caps=False))


async def test_a_spec_the_provider_cannot_honour_and_fails_is_caught() -> None:
    with pytest.raises(AssertionError, match="a facet the provider cannot honour raised a failure, not a refusal"):
        await _drive(check_refusals, _CapFailingSandbox())


async def test_a_reap_of_a_session_with_no_ttl_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session with no TTL was reaped"):
        await _drive(check_refusals, EveryRowReapingSandbox())


async def test_a_refusal_of_another_class_is_caught() -> None:
    with pytest.raises(AssertionError, match="a gone session was refused as a SandboxRefusedError, not a Sandbox"):
        await _drive(check_refusals, _OtherClassSandbox())


async def test_a_sleep_of_an_ephemeral_session_that_is_not_refused_is_caught() -> None:
    with pytest.raises(AssertionError, match="a sleep of an ephemeral session was not refused"):
        await _drive(check_refusals, NeverSleepingSandbox())


async def test_an_exec_that_runs_in_a_slept_session_is_caught() -> None:
    with pytest.raises(AssertionError, match="an exec in an asleep session was not refused"):
        await _drive(check_an_act_on_an_asleep_session, NeverSleepingSandbox())


async def test_an_error_of_the_provider_s_own_let_out_as_it_is_fails_the_check_with_it() -> None:
    with pytest.raises(RuntimeError, match="the suite's own error"):
        await _drive(check_failures, _OwnErrorLeakingSandbox())


async def test_a_failed_primitive_raised_as_a_refusal_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create whose primitive failed raised a refusal, not a failure"):
        await _drive(check_failures, _FailureRefusingSandbox())


async def test_a_failed_primitive_raised_as_another_failure_fails_the_check_with_it() -> None:
    with pytest.raises(SandboxError, match=r"^the create failed$"):
        await _drive(check_failures, _FailureReplacingSandbox())


async def test_a_reap_whose_end_failed_reported_done_is_caught() -> None:
    with pytest.raises(AssertionError, match="a reap whose end of an expired session failed reported done"):
        await _drive(check_failures, FailureSwallowingSandbox())


async def test_a_session_created_with_a_ttl_whose_info_carries_no_expiry_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session created with a TTL reports no expires_at"):
        await _drive(check_failures, ExpiryDroppingSandbox())
